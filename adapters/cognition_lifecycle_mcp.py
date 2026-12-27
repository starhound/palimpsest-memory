"""Opt-in MCP tools for the working-set lifecycle.

Registering these tools is the opt-in: pass an already constructed ``Engine``
(source, store, private state and optional maintenance policy). Mutations take an
explicit ``confirm`` argument that the caller must set to true; nothing here
supplies it. ``lifecycle_tick`` does nothing unless the engine was built with an
active, operator-authored ``MaintenancePolicy``. Engine state is bound to the
registering thread's SQLite connection, so handlers call it inline.
"""
from __future__ import annotations

from typing import Any

from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from palimpsest.cognition_lifecycle import Engine, WorkingSetConflict

_TOOLS = ("lifecycle_bind", "lifecycle_refresh", "lifecycle_status", "lifecycle_recheck", "lifecycle_output",
          "lifecycle_derived", "lifecycle_forget", "lifecycle_tick")


def register_lifecycle_tools(server: Any, engine: Engine | None) -> tuple[str, ...]:
    if engine is None:
        return ()
    if not isinstance(engine, Engine):
        raise TypeError("lifecycle tools require a lifecycle Engine")

    def guarded(call, *args, **kwargs):
        try:
            return call(*args, **kwargs)
        except (PermissionError, ValueError, WorkingSetConflict):
            raise ToolError("working set unavailable, unconfirmed or invalid arguments") from None
        except RuntimeError:
            raise ToolError("working set storage failed its integrity checks") from None

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True))
    async def lifecycle_bind(set_id: str, ids: list[str], request_id: str, confirm: bool = False) -> dict:
        """Pin exact source revisions as a working set. Needs confirm=true; never overwrites."""
        return guarded(engine.bind, set_id, ids, confirm=confirm, request_id=request_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=True))
    async def lifecycle_refresh(set_id: str, ids: list[str], expected_generation: int,
                                request_id: str, confirm: bool = False) -> dict:
        """Explicitly replace pins if the confirmed generation is still current."""
        return guarded(engine.refresh, set_id, ids, expected_generation=expected_generation,
                       request_id=request_id, confirm=confirm)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def lifecycle_status(set_id: str) -> dict:
        """Stored state of one working set; no source contact and no content."""
        return guarded(engine.status, set_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=True))
    async def lifecycle_recheck(set_id: str) -> dict:
        """Exactly recheck pins against the source; invalidates the set if evidence changed."""
        return guarded(engine.recheck, set_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, idempotentHint=True))
    async def lifecycle_output(set_id: str) -> dict:
        """Return current content only when two exact snapshots match every pin."""
        return guarded(engine.output, set_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def lifecycle_derived(set_id: str) -> dict:
        """Counts of materialized derived state for a verified set. No content."""
        return guarded(engine.derived, set_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True))
    async def lifecycle_forget(set_id: str, request_id: str, confirm: bool = False) -> dict:
        """Forget a working set record. Needs confirm=true."""
        return guarded(engine.forget, set_id, confirm=confirm, request_id=request_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def lifecycle_tick() -> dict:
        """Run one bounded maintenance pass; a no-op without an active operator policy."""
        return guarded(engine.tick)

    return _TOOLS
