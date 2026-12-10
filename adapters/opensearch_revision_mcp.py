"""MCP registration for native revision metadata and correction-history reads."""
from __future__ import annotations

from typing import Annotated, Any

from mcp.types import ToolAnnotations
from pydantic import Field

from palimpsest.opensearch_revision import (
    correction_history,
    inspect_retained,
    select_correction_edge,
    select_retained_revision,
)

__all__ = ['correction_history', 'inspect_retained', 'register_exact_revision_tool', 'register_revision_tools']


def register_revision_tools(server, authority, *, invoke):
    """Call with AuthorityToolServer, its scoped store and authenticated run hook.

    Register before serving MCP. If the history-bearing ``memory_inspect`` is
    exposed, change its existing binding to
    ``await invoke(inspect_retained, authority, id, operation='inspect')``.
    This registrar does not replace existing tools or install auth middleware.
    History omits the operation keyword because the base usage counter has no
    history dimension.
    """
    @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
    async def memory_correction_history(
        id: str, limit: Annotated[int, Field(ge=1, le=500, strict=True)] = 50,
    ) -> dict[str, Any]:
        """Read retained correction edges in the current authority scope."""
        return await invoke(correction_history, authority, id, limit)


def register_exact_revision_tool(server, authority, *, invoke):
    """Register the opt-in metadata lookup and its correction-edge selector."""
    @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
    async def memory_select_retained_revision(
        id: str, revision: Annotated[int, Field(ge=1, strict=True)],
    ) -> dict[str, Any]:
        """Read metadata for one exact retained audit revision, without its body."""
        return await invoke(select_retained_revision, authority, id, revision)

    @server.tool(annotations=ToolAnnotations.model_validate({'readOnlyHint': True}))
    async def memory_select_correction_edge(id: str, event_id: str) -> dict[str, Any]:
        """Resolve a committed correction to its exact before/after selectors, without bodies."""
        return await invoke(select_correction_edge, authority, id, event_id)