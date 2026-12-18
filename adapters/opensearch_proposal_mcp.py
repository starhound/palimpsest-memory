"""Opt-in protected MCP tools for exact add/edit/forget memory proposals.

The authority runner authenticates the native credential and enforces the
proposer/reviewer/receipt capability matrix before these handlers run.  The
handlers bind actor and scope from that authenticated principal and never
trust identity fields from the request payload.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import StrictInt

from palimpsest.opensearch_protected_review import ProtectedReviewRefusal
from palimpsest import opensearch_proposal_review as proposals


def register_proposal_tools(server: Any, aggregates: Any, authority_store: Any, *,
                            invoke: Callable[..., Any], principal: Callable[[], Any],
                            live_check: Callable[[Any, str], Any],
                            claim_decision: Callable[[Any, str], dict],
                            confirm_methods: tuple[Callable[..., Any], ...] | None = None) -> tuple[str, ...]:
    if aggregates is None or authority_store is None:
        raise ValueError("proposal tools require candidate aggregates and the authority store")
    if aggregates.scope != authority_store.scope:
        raise ValueError("proposal aggregates must use the authority scope")
    if not callable(invoke) or not callable(principal) or not callable(live_check) or not callable(claim_decision):
        raise ValueError("proposal tools require principal, live grant and decision claim hooks")
    if confirm_methods is not None and (not isinstance(confirm_methods, tuple)
            or len(confirm_methods) != 3 or not all(callable(item) for item in confirm_methods)):
        raise ValueError("confirmation audit methods must be append, read and verify callables")

    async def call(method: Callable[..., Any], *args: Any, write: bool = False,
                   operation: str | None = None,
                   protected_request_id: str | None = None) -> Any:
        try:
            return await invoke(method, *args, write=write, operation=operation,
                                protected_request_id=protected_request_id)
        except ProtectedReviewRefusal as exc:
            raise ToolError(exc.code) from None
        except ToolError:
            raise
        except (PermissionError, ValueError, RuntimeError) as exc:
            raise ToolError("proposal unavailable or invalid arguments") from exc

    def current_principal():
        actor = principal()
        if not isinstance(getattr(actor, "principal_id", None), str) or not actor.principal_id:
            raise ToolError("unauthorized")
        return actor

    def capability_of(actor, expected: str) -> None:
        cached = tuple(getattr(actor, "capabilities", ()) or ())
        if cached != (expected,):
            raise ToolError("request_denied")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_proposal_submit(operation: str, intent: str, request_id: str,
                                     target: str | None = None,
                                     expected_revision: StrictInt | None = None,
                                     content: str | None = None,
                                     source: str | None = None,
                                     category: str | None = None) -> dict:
        """Submit one exact add/edit/forget proposal as the authenticated proposer."""
        actor = current_principal()
        capability_of(actor, "proposal_submit")
        def method():
            return proposals.submit(
                aggregates, operation=operation, intent=intent, request_id=request_id,
                owner_actor=actor.principal_id, target=target,
                expected_revision=expected_revision, content=content, source=source,
                category=category)
        return await call(method, write=True, operation="proposal_submit")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_proposal_inspect(proposal_id: str) -> dict:
        """Inspect one own proposal (proposer) or one scoped proposal (reviewer)."""
        actor = current_principal()
        capability = "proposal_review" if "proposal_review" in tuple(
            getattr(actor, "capabilities", ()) or ()) else "proposal_submit"
        capability_of(actor, capability)
        return await call(
            lambda: proposals.inspect(aggregates, proposal_id,
                                      actor=actor.principal_id, capability=capability),
            write=False, operation=None)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_proposal_list(state: str = "pending", limit: StrictInt = 20,
                                   after: str | None = None) -> dict:
        """List proposal metadata without content; proposers see only their own."""
        actor = current_principal()
        capability = "proposal_review" if "proposal_review" in tuple(
            getattr(actor, "capabilities", ()) or ()) else "proposal_submit"
        capability_of(actor, capability)
        return await call(
            lambda: proposals.list_proposals(aggregates, actor=actor.principal_id,
                                             capability=capability, state=state,
                                             limit=limit, after=after),
            write=False, operation=None)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_proposal_preview(proposal_id: str, decision: str = "approve") -> dict:
        """Persist one exact reviewer-bound envelope for a later proposal decision."""
        actor = current_principal()
        capability_of(actor, "proposal_review")
        return await call(
            lambda: proposals.preview(aggregates, authority_store, proposal_id,
                                      decision, actor, live_check),
            write=True, operation="proposal_preview")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_proposal_decide(proposal_id: str, decision: str,
                                     review_envelope_sha256: str,
                                     expected_proposal_revision: StrictInt,
                                     request_id: str,
                                     confirmed_intent_sha256: str,
                                     confirmed_content_sha256: str | None = None,
                                     reason: str | None = None) -> dict:
        """Approve or reject one exact previewed proposal with reviewer attribution."""
        actor = current_principal()
        capability_of(actor, "proposal_review")
        return await call(
            lambda: proposals.decide(
                aggregates, authority_store, proposal_id, decision,
                review_envelope_sha256, expected_proposal_revision, request_id,
                confirmed_intent_sha256, confirmed_content_sha256, reason,
                actor, live_check, claim_decision),
            write=True, operation="proposal_decide", protected_request_id=request_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def memory_proposal_receipt(proposal_id: str, request_id: str) -> dict:
        """Read a committed content-free decision receipt; never reapplies or audits."""
        actor = current_principal()
        capability_of(actor, "proposal_receipt")
        return await call(
            lambda: proposals.receipt(aggregates, proposal_id, request_id, actor, live_check),
            write=False, operation=None)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def memory_proposal_confirm(proposal_id: str, request_id: str) -> dict:
        """Recover the single confirmed decision audit from the persisted decision intent.

        Authorized for the deciding reviewer's live proposal_review grant.  It
        never reapplies the memory mutation or changes the proposal receipt and
        works before and after preview expiry; deduplicated by decision identity.
        """
        actor = current_principal()
        capability_of(actor, "proposal_review")
        if confirm_methods is None:
            raise ToolError("confirmation audit unavailable")
        append_audit, read_audit, verify_audit = confirm_methods
        return await call(
            lambda: proposals.confirm_audit(
                aggregates, proposal_id, request_id, actor, live_check,
                append_audit, read_audit, verify_audit),
            write=True, operation="proposal_confirm")

    return ("memory_proposal_submit", "memory_proposal_inspect", "memory_proposal_list",
            "memory_proposal_preview", "memory_proposal_decide", "memory_proposal_receipt",
            "memory_proposal_confirm")
