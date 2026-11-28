"""Selective exports redact before hashing and retain caller visibility."""

import json
import tempfile
import unittest
from pathlib import Path

from palimpsest.identity import Identity
from palimpsest.session_handoff import validate_document
from palimpsest.store import Store


class SessionExportSelectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = Store(
            Path(temporary.name) / "db", namespace="exports", workspace="w"
        )
        from palimpsest.service import Service

        Service(self.store)
        self.owner = Identity("owner", "test", "w")
        self.store.session_put(
            "handoff", "Secret token: synthetic-secret-value", source="secret-source"
        )
        self.store.session_put("handoff", "Visible next step", source="fixture")
        self.store.session_pin("handoff", "Hidden pin: synthetic-private-value")
        self.rows = self.store.session_get("handoff", limit=1000)
        with self.store.transaction() as db:
            db.execute(
                "UPDATE memories SET owner_agent='owner',owner_deployment='test'"
            )
            db.execute(
                "UPDATE memories SET owner_agent='other' WHERE id=?",
                (self.rows[-1]["id"],),
            )

    def export(self, **kwargs):
        from palimpsest.session_export_selection import export_selected

        return export_selected(self.store, "handoff", principal=self.owner, **kwargs)

    def test_selected_fields_are_redacted_before_integrity_hashing(self):
        receipt = self.export(
            item_ids=[self.rows[0]["id"]], redact_fields=["content", "source", "pinned"]
        )
        body = validate_document(receipt["document"])
        self.assertEqual(len(body["items"]), 1)
        self.assertEqual(body["items"][0]["content"], "[redacted]")
        self.assertEqual(body["items"][0]["source"], "redacted")
        self.assertFalse(body["items"][0]["pinned"])
        encoded = json.dumps(receipt)
        self.assertNotIn("synthetic-secret", encoded)
        self.assertNotIn("secret-source", encoded)
        self.assertNotIn("synthetic-private", encoded)
        self.assertEqual(receipt["manifest"]["redacted_field_count"], 3)
        self.assertEqual(receipt["hash_semantics"], "integrity_only_not_authentication")

    def test_hidden_pins_and_inaccessible_selections_never_appear(self):
        result = self.export(include_pins=True)
        self.assertEqual(result["item_count"], 2)
        self.assertNotIn("synthetic-private", json.dumps(result))
        self.assertEqual(result["manifest"]["omitted_reason_counts"]["inaccessible"], 1)
        hidden = self.export(item_ids=[self.rows[-1]["id"]], include_pins=True)
        unknown = self.export(item_ids=["unknown-id"], include_pins=True)
        self.assertEqual(hidden["document"], unknown["document"])

    def test_empty_selection_is_valid_and_export_does_not_write(self):
        with self.store.read_connection() as db:
            before = list(db.iterdump())
        receipt = self.export(item_ids=[])
        self.assertEqual(validate_document(receipt["document"])["items"], [])
        self.assertEqual(receipt["item_count"], 0)
        with self.store.read_connection() as db:
            self.assertEqual(list(db.iterdump()), before)

    def test_foreign_session_and_invalid_selection_are_refused(self):
        from palimpsest.session_export_selection import export_selected

        other = Store(self.store._path, namespace="exports", workspace="other")
        with self.assertRaises(KeyError):
            export_selected(other, "handoff")
        for kwargs in (
            {"item_ids": "all"},
            {"redact_fields": ["scope"]},
            {"include_pins": 1},
            {"item_ids": ["a"] * 1001},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.export(**kwargs)

    def test_unsupported_format_version_stays_refused_after_rehash(self):
        from palimpsest.session_handoff import HandoffError, _digest

        document = self.export()["document"]
        document["version"] = 99
        document["sha256"] = _digest(
            {k: v for k, v in document.items() if k != "sha256"}
        )
        with self.assertRaises(HandoffError):
            validate_document(document)

    def test_actual_cli_redacts_without_changing_the_database(self):
        import subprocess
        import sys

        with self.store.read_connection() as db:
            before = list(db.iterdump())
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "palimpsest.cli",
                "--db",
                str(self.store._path),
                "--namespace",
                "exports",
                "--workspace",
                "w",
                "session-export-select",
                "handoff",
                "--redact-fields",
                '["content","source"]',
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        document = validate_document(json.loads(result.stdout)["document"])
        self.assertEqual(len(document["items"]), 2)
        self.assertNotIn("synthetic-secret", result.stdout)
        self.assertNotIn("synthetic-private", result.stdout)
        with self.store.read_connection() as db:
            self.assertEqual(list(db.iterdump()), before)

    def test_authenticated_mcp_uses_caller_visibility_and_strict_bounds(self):
        import asyncio
        from unittest.mock import patch

        import httpx

        from adapters import palimpsest_mcp as adapter
        from adapters import palimpsest_mcp_http as transport
        from palimpsest.service import Service

        service = Service(self.store, require_principal=True)
        service.security.provision(
            "owner", "test", "w", "agent", token="synthetic-export-reader"
        )
        server = adapter.StrictFastMCP("selective-export-fixture")
        server.add_tool(adapter.session_export_select)

        async def exercise():
            with (
                patch.object(adapter, "mcp", server),
                patch.object(adapter, "_service", None),
            ):
                app = transport.create_app(service)
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="http://localhost:8000",
                    ) as client:
                        headers = {
                            "Authorization": "Bearer synthetic-export-reader",
                            "Accept": "application/json, text/event-stream",
                        }
                        initialized = await client.post(
                            "/mcp",
                            headers=headers,
                            json={
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "initialize",
                                "params": {
                                    "protocolVersion": "2025-03-26",
                                    "capabilities": {},
                                    "clientInfo": {
                                        "name": "selective-export-test",
                                        "version": "1",
                                    },
                                },
                            },
                        )
                        self.assertIn("serverInfo", initialized.json()["result"])
                        for limit, refused in ((10, False), (True, True), (1001, True)):
                            response = await client.post(
                                "/mcp",
                                headers=headers,
                                json={
                                    "jsonrpc": "2.0",
                                    "id": 2,
                                    "method": "tools/call",
                                    "params": {
                                        "name": "session_export_select",
                                        "arguments": {
                                            "session_id": "handoff",
                                            "include_pins": True,
                                            "redact_fields": ["content", "source"],
                                            "limit": limit,
                                        },
                                    },
                                },
                            )
                            result = response.json()["result"]
                            self.assertEqual(bool(result.get("isError")), refused)
                            if not refused:
                                receipt = json.loads(result["content"][0]["text"])
                                self.assertEqual(receipt["item_count"], 2)
                                self.assertEqual(
                                    receipt["manifest"]["omitted_reason_counts"][
                                        "inaccessible"
                                    ],
                                    1,
                                )
                                self.assertNotIn(
                                    "synthetic-private", json.dumps(receipt)
                                )

        asyncio.run(exercise())
