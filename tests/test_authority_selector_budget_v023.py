"""Synthetic RPC budget and safety regressions for the authority selector."""

from __future__ import annotations

import hashlib
import json
import unittest
from email.message import Message
from io import BytesIO
from unittest.mock import patch
from urllib.response import addinfourl

from palimpsest.authority_client import AuthorityClientError
from palimpsest.cognition import Authority, ExactMetadataUnavailable, _Unavailable


class AuthoritySelectorBudgetV023(unittest.TestCase):
    @staticmethod
    def _fixture(*, exact_bridge=True):
        ident = "a" * 32
        authority_id = "b" * 64
        content = "Cobalt archive reference."
        updated = "2020-01-01T00:00:00Z"
        events = []
        state = {
            "drift_after_search": False,
            "withdraw_after_search": False,
            "drift_final_identity": False,
            "withdraw_exact_tool_final": False,
            "retained_revision": 1,
            "final_health_override": {},
        }
        exact_schema = {
            "tools": [
                {
                    "name": "memory_select_retained_revision",
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "revision": {"type": "integer", "minimum": 1},
                        },
                        "required": ["id", "revision"],
                    },
                }
            ],
        }

        def rpc(request, *, timeout):
            message = json.loads(request.data)
            method = message["method"]
            params = message["params"]
            operation = params.get("name", method)
            previous_operation = events[-1][0] if events else None
            previous_previous_operation = events[-2][0] if len(events) >= 2 else None
            events.append((operation, request.get_header("Authorization")))
            if method == "tools/list":
                data = (
                    {"tools": []}
                    if (
                        state["withdraw_exact_tool_final"]
                        and previous_previous_operation
                        == "memory_select_retained_revision"
                    )
                    or (
                        state["withdraw_after_search"]
                        and previous_previous_operation == "memory_search_hybrid"
                    )
                    else exact_schema
                )
            elif operation == "memory_health":
                data = {
                    "status": "ok",
                    "engine": "Palimpsest",
                    "memory_backend": "opensearch",
                    "authoritative": True,
                    "namespace": "demo",
                    "workspace": "desk",
                    "embedding_dimension": 768,
                    "credential_role": "read",
                    "cognition_authority_id": (
                        "c" * 64
                        if (
                            state["drift_final_identity"]
                            and previous_operation == "memory_select_retained_revision"
                        )
                        or (
                            state["drift_after_search"]
                            and previous_operation == "memory_search_hybrid"
                        )
                        else authority_id
                    ),
                }
                if previous_operation == "memory_select_retained_revision":
                    data.update(state["final_health_override"])
            elif operation == "memory_search_hybrid":
                data = {"results": [{"id": ident, "revision": 1}]}
            elif operation == "memory_inspect":
                data = {
                    "id": ident,
                    "namespace": "demo",
                    "workspace": "desk",
                    "revision": 1,
                    "status": "active",
                    "conflict_status": None,
                    "category": "fact",
                    "source": "fixture",
                    "content": content,
                    "updated_at": updated,
                }
            elif operation == "memory_select_retained_revision":
                data = {
                    "id": ident,
                    "revision": state["retained_revision"],
                    "status": "active",
                    "category": "fact",
                    "source": "fixture",
                    "updated_at": updated,
                    "content_sha256": hashlib.sha256(content.encode()).hexdigest(),
                    "t_valid": updated,
                    "t_invalid": None,
                }
            else:
                raise AssertionError(f"unexpected synthetic RPC: {operation}")

            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": data
                    if method == "tools/list"
                    else {"structuredContent": data},
                }
            ).encode()
            headers = Message()
            headers["Content-Type"] = "application/json"
            return addinfourl(BytesIO(body), headers, request.full_url, 200)

        source = Authority(
            "http://127.0.0.1:15301/mcp",
            "demo",
            "desk",
            "r" * 32,
            exact_bridge=exact_bridge,
        )
        return source, ident, events, state, rpc

    def _select(self, source, rpc):
        with patch.object(source._client._opener, "open", side_effect=rpc):
            return source.select("Cobalt", {"max_ids": 4, "max_bytes": 4096})

    def test_identity_and_tool_must_still_match_after_search_before_inspect(self):
        for change in ("drift_after_search", "withdraw_after_search"):
            with self.subTest(change=change):
                source, _, events, state, rpc = self._fixture()
                state[change] = True
                with self.assertRaises(ExactMetadataUnavailable):
                    self._select(source, rpc)
                methods = [name for name, _ in events]
                self.assertIn("memory_search_hybrid", methods)
                self.assertNotIn("memory_inspect", methods)
                self.assertNotIn("memory_select_retained_revision", methods)

    def test_exact_selector_keeps_discovery_read_and_delivery_boundaries(self):
        source, ident, events, _, rpc = self._fixture()

        selected = self._select(source, rpc)

        self.assertEqual([ref["id"] for ref in selected["refs"]], [ident])
        self.assertEqual(
            [event[0] for event in events],
            [
                "memory_health",
                "tools/list",
                "memory_search_hybrid",
                "memory_health",
                "tools/list",
                "memory_inspect",
                "memory_health",
                "memory_select_retained_revision",
                "memory_health",
                "tools/list",
            ],
        )
        self.assertTrue(all(token == "Bearer " + "r" * 32 for _, token in events))

    def test_final_exact_preflight_refuses_identity_tool_scope_and_role_drift(self):
        source, _, _, state, rpc = self._fixture()
        self._select(source, rpc)  # Pins the exact authority identity.

        state["drift_final_identity"] = True
        with self.assertRaises(ExactMetadataUnavailable):
            self._select(source, rpc)

        state["drift_final_identity"] = False
        state["withdraw_exact_tool_final"] = True
        with self.assertRaises(ExactMetadataUnavailable):
            self._select(source, rpc)

        state["withdraw_exact_tool_final"] = False
        for override in ({"namespace": "other"}, {"credential_role": "write"}):
            state["final_health_override"] = override
            with (
                self.subTest(override=override),
                self.assertRaises(AuthorityClientError),
            ):
                self._select(source, rpc)

    def test_exact_revision_mismatch_still_refuses_selection(self):
        source, _, _, state, rpc = self._fixture()
        state["retained_revision"] = 2

        with self.assertRaises(_Unavailable):
            self._select(source, rpc)

    def test_ordinary_selector_keeps_health_preflight_boundaries(self):
        source, ident, events, _, rpc = self._fixture(exact_bridge=False)

        selected = self._select(source, rpc)

        self.assertEqual([ref["id"] for ref in selected["refs"]], [ident])
        self.assertEqual(
            [event[0] for event in events],
            [
                "memory_health",
                "memory_search_hybrid",
                "memory_health",
                "memory_inspect",
                "memory_health",
                "memory_select_retained_revision",
            ],
        )
        self.assertTrue(all(token == "Bearer " + "r" * 32 for _, token in events))


if __name__ == "__main__":
    unittest.main()
