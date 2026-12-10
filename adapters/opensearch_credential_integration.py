"""Bridge native OpenSearch credentials into the authority MCP surface."""
from typing import Any

from palimpsest.security import AuthenticationError, CredentialRegistry


class OpenSearchAuthorityCredentialAdapter:
    """Expose native registry tokens using the authority app's role contract.

    ``authenticate`` deliberately returns only the authority app's existing
    ``read``/``write`` capability labels. The registry remains authoritative
    for token validity, workspace scope, role and revocation on every request.
    """

    def __init__(self, registry):
        self.registry = registry
        self.writer_label = 'native-registry-writer'

    def authenticate_principal(self, token, workspace):
        if workspace is None:
            raise AuthenticationError('unauthorized')
        return self.registry.authenticate(token, workspace=workspace)

    def authenticate(self, token, workspace=None):
        principal = self.authenticate_principal(token, workspace)
        if principal.role == "agent":
            return "read"
        if principal.role in {"read-write", "admin"}:
            return "write"
        raise AuthenticationError("unauthorized")


def register_credential_management_tools(server, registry, current_principal, *, workspace):
    """Register admin-only management tools on a FastMCP-compatible server.

    ``current_principal`` must return the principal authenticated for the
    current MCP request. Public credential creation is limited to ``agent``
    and ``read-write``; no registration path can create an administrator.
    Returned callables are exposed for integration tests and custom hosts.
    """
    if not isinstance(workspace, str) or not workspace.strip():
        raise ValueError("credential management workspace is required")

    def require_admin():
        return CredentialRegistry.require(current_principal(), "admin", workspace)

    @server.tool()
    def credential_create(agent: str, deployment: str, role: str = "agent") -> dict[str, Any]:
        """Create a workspace-scoped non-admin credential; return its token once."""
        require_admin()
        if role not in {"agent", "read-write"}:
            raise ValueError("registration cannot grant the admin role")
        return registry.provision(agent, deployment, workspace, role)

    @server.tool()
    def credential_list() -> dict[str, Any]:
        """List scoped credential metadata without token material."""
        actor = require_admin()
        return registry.list(actor=actor)

    @server.tool()
    def credential_rotate(credential_id: str) -> dict[str, Any]:
        """Rotate a credential; the replacement token is returned once."""
        actor = require_admin()
        return registry.rotate(credential_id, actor=actor)

    @server.tool()
    def credential_revoke(credential_id: str) -> dict[str, Any]:
        """Revoke a credential immediately for subsequent authentication."""
        actor = require_admin()
        return registry.revoke(credential_id, actor=actor)

    return {
        "credential_create": credential_create,
        "credential_list": credential_list,
        "credential_rotate": credential_rotate,
        "credential_revoke": credential_revoke,
    }
