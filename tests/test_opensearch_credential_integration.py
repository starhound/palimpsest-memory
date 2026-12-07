import unittest
from unittest.mock import Mock

from adapters.opensearch_credential_integration import (
    OpenSearchAuthorityCredentialAdapter,
    register_credential_management_tools,
)
from palimpsest.security import AuthenticationError, Principal, RoleError


class _ToolServer:
    def tool(self):
        return lambda function: function


class CredentialIntegrationTests(unittest.TestCase):
    def test_adapter_maps_native_roles_without_changing_scope(self):
        registry = Mock()
        registry.authenticate.side_effect = [
            Principal("p1", "reader", "deploy", "ws", "agent", "c1"),
            Principal("p2", "writer", "deploy", "ws", "read-write", "c2"),
            Principal("p3", "admin", "deploy", "ws", "admin", "c3"),
        ]
        credentials = OpenSearchAuthorityCredentialAdapter(registry)
        self.assertEqual(credentials.authenticate("read-token", "ws"), "read")
        self.assertEqual(credentials.authenticate("write-token", "ws"), "write")
        self.assertEqual(credentials.authenticate("admin-token", "ws"), "write")
        self.assertEqual(registry.authenticate.call_args_list[0].kwargs, {"workspace": "ws"})

    def test_management_registrar_never_allows_registration_of_admin(self):
        registry = Mock()
        server = _ToolServer()
        tools = register_credential_management_tools(server, registry, lambda: Principal(
            "admin-id", "operator", "deploy", "ws", "admin", "admin-credential"
        ), workspace="ws")
        with self.assertRaises(ValueError):
            tools["credential_create"]("root", "deploy", "admin")
        registry.provision.assert_not_called()

    def test_management_calls_are_admin_scoped_and_return_registry_receipts(self):
        registry = Mock()
        registry.provision.return_value = {"credential_id": "c", "token": "one-time"}
        registry.list.return_value = {"results": []}
        actor = Principal("admin-id", "operator", "deploy", "ws", "admin", "admin-c")
        server = _ToolServer()
        tools = register_credential_management_tools(server, registry, lambda: actor, workspace="ws")
        created = tools["credential_create"]("worker", "deploy", "read-write")
        self.assertEqual(created["token"], "one-time")
        registry.provision.assert_called_once_with("worker", "deploy", "ws", "read-write")
        self.assertEqual(tools["credential_list"](), {"results": []})
        self.assertEqual(registry.list.call_args.kwargs, {"actor": actor})

        denied = register_credential_management_tools(server, registry, lambda: Principal(
            "reader-id", "reader", "deploy", "ws", "agent", "reader-c"
        ), workspace="ws")
        with self.assertRaises(RoleError):
            denied["credential_list"]()
        with self.assertRaises(RoleError):
            denied["credential_create"]("other", "deploy", "agent")

    def test_authentication_errors_fail_closed(self):
        registry = Mock()
        registry.authenticate.side_effect = AuthenticationError("unauthorized")
        credentials = OpenSearchAuthorityCredentialAdapter(registry)
        with self.assertRaises(AuthenticationError):
            credentials.authenticate("bad", "ws")


if __name__ == "__main__":
    unittest.main()
