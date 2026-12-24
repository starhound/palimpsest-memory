"""Opt-in authenticated MCP tools for OpenSearch candidate capture/review.

The authority app can wire ``register_candidate_tools`` without changing its
shared handler module. Supplying the dedicated aggregate store is the opt-in;
all registered operations go through the authority app's authenticated runner
as writes, so the generic read credential cannot inspect candidate content.
"""
from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Annotated, Any

from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field, StrictInt

from palimpsest.candidate_adjudication import public_provenance, vector_receipt
from palimpsest.opensearch_candidates import CandidateState
from palimpsest.opensearch_protected_review import (
    ProtectedReviewRefusal,
    approve as protected_review_approve,
    decision_receipt as protected_decision_receipt,
    preview as protected_review_preview,
    reject as protected_review_reject,
)


def _summary(row: dict[str, Any]) -> dict[str, Any]:
    """Expose a deliberately small candidate result, never its internal links."""
    return {key: row[key] for key in ("id", "status", "revision", "confirmation_sha256",
                                      "authority_memory_id", "authority_revision", "authority_status") if key in row}


def _inspection(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in ("id", "status", "revision", "content", "confirmation_sha256") if key in row}


def _register_protected_candidate_tools(server: Any, candidate_service: Any, *,
                                        aggregate_store: Any, authority_store: Any,
                                        invoke: Callable[..., Any], principal: Callable[[], Any],
                                        live_check: Callable[[Any, str], Any],
                                        claim_decision: Callable[[Any, str], dict] | None = None) -> tuple[str, ...]:
    """Register protected review tools bound to one reviewed envelope.

    The authority runner authenticates the native credential and enforces the
    proposer/reviewer capability matrix before these handlers run.  These
    closures add exact preview/decision binding, owner-scoped proposal reads
    and typed summaries; they never bypass the runner's live grant checks.
    """

    async def call(method: Callable[..., Any], *args: Any, operation: str | None,
                   protected_request_id: str | None = None) -> Any:
        try:
            return await invoke(method, *args, write=True, operation=operation,
                                protected_request_id=protected_request_id)
        except ProtectedReviewRefusal as exc:
            raise ToolError(exc.code) from None
        except ToolError:
            raise
        except (PermissionError, ValueError, RuntimeError) as exc:
            raise ToolError("candidate unavailable or invalid arguments") from exc

    def current_actor() -> str:
        actor = principal()
        actor_id = getattr(actor, "principal_id", None)
        if not isinstance(actor_id, str) or not actor_id:
            raise ToolError("unauthorized")
        return actor_id

    def is_proposer(actor) -> bool:
        return "proposal_submit" in tuple(getattr(actor, "capabilities", ()) or ())

    async def enqueue(method: Callable[..., Any], turn_id: str, content: str, facts: list[str],
                      request_id: str, **consent: Any) -> dict[str, Any]:
        owner = current_actor()

        def capture_for_audit():
            result = method(turn_id, content, facts, request_id=request_id, owner_actor=owner, **consent)
            first = result["candidates"][0]
            return {**result, "id": first["id"], "revision": first["revision"]}

        result = await call(capture_for_audit, operation="candidate_capture")
        return {"turn_id": result["turn_id"], "source_sha256": result["source_sha256"],
                "candidates": [_summary(row) for row in result["candidates"]]}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def candidate_capture(turn_id: str, content: str, facts: list[str], request_id: str) -> dict:
        """Manually capture proposed facts in the separately configured review queue."""
        return await enqueue(candidate_service.capture, turn_id, content, facts, request_id)

    @server.tool(annotations=ToolAnnotations.model_validate({"readOnlyHint": False}))
    async def candidate_capture_automatic(turn_id: str, content: str, facts: list[str], request_id: str,
                                          expected_consent_actor: str,
                                          expected_consent_version: Annotated[StrictInt, Field(ge=1, le=500)]) -> dict:
        """Capture proposals only under the authenticated writer's exact current explicit grant."""
        return await enqueue(candidate_service.capture_automatic, turn_id, content, facts, request_id,
                             expected_consent_actor=expected_consent_actor,
                             expected_consent_version=expected_consent_version)

    def inspect_protected(candidate_id: str) -> dict[str, Any]:
        try:
            row = candidate_service.inspect(candidate_id)
        except (ValueError, KeyError):
            # Absent and foreign-owner proposals produce the same public answer.
            raise ToolError("not_found") from None
        actor = principal()
        if is_proposer(actor) and row.get("owner_actor") != current_actor():
            raise ToolError("not_found")
        return _inspection(row)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def candidate_inspect(candidate_id: str) -> dict:
        """Inspect one own proposal (proposer) or one pending proposal (reviewer)."""
        return await call(inspect_protected, candidate_id, operation="candidate_inspect")

    def list_protected(state: CandidateState = "pending", limit: int = 20,
                       after: str | None = None) -> dict[str, Any]:
        page = candidate_service.list(state, limit, after)
        actor = principal()
        if is_proposer(actor):
            candidates = []
            for row in page["candidates"]:
                try:
                    full = candidate_service.inspect(row["id"])
                except (ValueError, KeyError):
                    continue
                if full.get("owner_actor") == current_actor():
                    candidates.append(row)
            page = {**page, "candidates": candidates}
        return page

    @server.tool(annotations=ToolAnnotations.model_validate({"readOnlyHint": False}))
    async def candidate_list(state: CandidateState = "pending",
                             limit: Annotated[StrictInt, Field(ge=1, le=50)] = 20,
                             after: str | None = None) -> dict:
        """List candidate metadata without plaintext; proposers see only their own."""
        return await call(list_protected, state, limit, after, operation="candidate_list")

    @server.tool(annotations=ToolAnnotations.model_validate({"readOnlyHint": False}))
    async def candidate_review_preview(candidate_id: str,
                                       operation: str = "candidate_review_approve") -> dict:
        """Persist one exact reviewer-bound envelope for a later approve/reject decision."""
        def method():
            return protected_review_preview(
                candidate_service, authority_store, candidate_id, operation, principal(), live_check)
        return await call(method, operation="candidate_review_preview")

    def approve_result(result: dict[str, Any]) -> dict[str, Any]:
        out = dict(result)
        out.setdefault("candidate_id", out.get("id"))
        out.setdefault("memory_id", out.get("authority_memory_id"))
        return out

    @server.tool(annotations=ToolAnnotations.model_validate({"readOnlyHint": False}))
    async def candidate_review_approve(candidate_id: str, confirmed_content_sha256: str,
                                       review_envelope_sha256: str | None = None,
                                       expected_revision: StrictInt | None = None,
                                       request_id: str = "") -> dict:
        """Approve one exact previewed candidate after independent reviewer authentication."""
        def method():
            return protected_review_approve(
                candidate_service, authority_store, candidate_id, confirmed_content_sha256,
                review_envelope_sha256, expected_revision, request_id, principal(), live_check,
                claim_decision)
        return approve_result(await call(method, operation="candidate_review_approve",
                                         protected_request_id=request_id))

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def candidate_approve(candidate_id: str, confirmed_content_sha256: str,
                                review_envelope_sha256: str | None = None,
                                expected_revision: StrictInt | None = None,
                                request_id: str = "") -> dict:
        """Protected alias: exact previewed approval, never legacy shared-trust approval."""
        def method():
            return protected_review_approve(
                candidate_service, authority_store, candidate_id, confirmed_content_sha256,
                review_envelope_sha256, expected_revision, request_id, principal(), live_check,
                claim_decision)
        return approve_result(await call(method, operation="candidate_review_approve",
                                         protected_request_id=request_id))

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def candidate_recover(candidate_id: str, confirmed_content_sha256: str,
                                review_envelope_sha256: str | None = None,
                                expected_revision: StrictInt | None = None,
                                request_id: str = "") -> dict:
        """Protected alias: resume an exact previewed approval using its original request ID."""
        def method():
            return protected_review_approve(
                candidate_service, authority_store, candidate_id, confirmed_content_sha256,
                review_envelope_sha256, expected_revision, request_id, principal(), live_check,
                claim_decision)
        return approve_result(await call(method, operation="candidate_review_approve",
                                         protected_request_id=request_id))

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def candidate_reject(candidate_id: str, request_id: str = "",
                               review_envelope_sha256: str | None = None,
                               expected_revision: StrictInt | None = None,
                               reason: str | None = None) -> dict:
        """Reject one exact previewed pending candidate with reviewer attribution."""
        def method():
            result = protected_review_reject(
                candidate_service, authority_store, candidate_id, request_id,
                review_envelope_sha256, expected_revision, reason, principal(), live_check,
                claim_decision)
            return {**result, "candidate_id": candidate_id}
        return await call(method, operation="candidate_reject", protected_request_id=request_id)

    @server.tool(annotations=ToolAnnotations.model_validate({"readOnlyHint": True}))
    async def candidate_decision_receipt(candidate_id: str, request_id: str) -> dict:
        """Read a committed content-free candidate decision receipt; never reapplies."""
        actor = principal()
        cached = tuple(getattr(actor, "capabilities", ()) or ())
        if cached != ("proposal_receipt",):
            raise ToolError("request_denied")
        return await call(
            lambda: protected_decision_receipt(
                candidate_service, authority_store, candidate_id, request_id, actor, live_check),
            operation=None)

    @server.tool(annotations=ToolAnnotations.model_validate({"readOnlyHint": False}))
    async def capture_consent_inspect() -> dict[str, Any]:
        """Inspect consent policy for this configured proposer identity."""
        return await call(partial(candidate_service.capture_consent_inspect, actor=current_actor()),
                          operation=None)

    @server.tool(annotations=ToolAnnotations.model_validate({"readOnlyHint": False}))
    async def capture_consent_history(limit: Annotated[StrictInt, Field(ge=1, le=500)] = 50) -> dict[str, Any]:
        """Read append-only consent receipts without source content."""
        return await call(partial(candidate_service.capture_consent_history, actor=current_actor(), limit=limit),
                          operation=None)

    @server.tool(annotations=ToolAnnotations.model_validate({"readOnlyHint": False}))
    async def capture_consent_set(state: str, denied_categories: list[str], retention: str,
                                  existing_history: str, source: str, expected_version: StrictInt) -> dict[str, Any]:
        """Record a version-checked capture policy; never erases existing history."""
        return await call(partial(candidate_service.capture_consent_set, actor=current_actor(), state=state,
                                  denied_categories=denied_categories, retention=retention,
                                  existing_history=existing_history, source=source,
                                  expected_version=expected_version), operation="capture_consent_set")

    return ("candidate_capture", "candidate_capture_automatic", "candidate_inspect", "candidate_list",
            "capture_consent_inspect", "capture_consent_history", "capture_consent_set",
            "candidate_review_preview", "candidate_review_approve", "candidate_approve",
            "candidate_recover", "candidate_reject", "candidate_decision_receipt")


def register_candidate_tools(server: Any, candidate_service: Any = None, *,
                             aggregate_store: Any = None, authority_store: Any = None,
                             invoke: Callable[..., Any] | None = None,
                             actor: str | Callable[[], str] = "authority-writer",
                             protected_review: bool = False,
                             principal: Callable[[], Any] | None = None,
                             live_check: Callable[[Any, str], Any] | None = None,
                             claim_decision: Callable[[Any, str], dict] | None = None) -> tuple[str, ...]:
    """Register candidate tools only when a dedicated aggregate is explicitly injected.

    ``invoke`` must be the host authority's authenticated operation runner. It
    receives ``write=True`` for every operation, preserving the host's role,
    scope, admission, audit, and error handling policies.  ``protected_review``
    is explicit opt-in; legacy shared-trust registration is unchanged.
    """
    if candidate_service is None:
        return ()
    if aggregate_store is None or candidate_service.aggregates is not aggregate_store:
        raise ValueError("candidate tools require their explicitly configured aggregate store")
    if authority_store is None:
        raise ValueError("candidate tools require the configured memory authority")
    if aggregate_store.backend.index == authority_store.backend.index:
        raise ValueError("candidate aggregates must use a separate OpenSearch store")
    if aggregate_store.scope != authority_store.scope:
        raise ValueError("candidate aggregates must use the authority scope")
    if invoke is None or not callable(invoke):
        raise ValueError("candidate tools require the authenticated authority runner")
    if protected_review:
        if not callable(principal) or not callable(live_check):
            raise ValueError("protected candidate tools require principal and live grant checks")
        return _register_protected_candidate_tools(
            server, candidate_service, aggregate_store=aggregate_store,
            authority_store=authority_store, invoke=invoke, principal=principal,
            live_check=live_check, claim_decision=claim_decision)

    async def call(method: Callable[..., Any], *args: Any, operation: str | None) -> Any:
        try:
            return await invoke(method, *args, write=True, operation=operation)
        except ToolError:
            raise
        except (PermissionError, ValueError, RuntimeError) as exc:
            raise ToolError("candidate unavailable or invalid arguments") from exc

    def current_actor():
        return actor() if callable(actor) else actor

    async def enqueue(method: Callable[..., Any], turn_id: str, content: str, facts: list[str],
                      request_id: str, **consent: Any) -> dict[str, Any]:
        owner = current_actor()

        def capture_for_audit():
            result = method(turn_id, content, facts, request_id=request_id, owner_actor=owner, **consent)
            # The authority runner's confirmed-write audit expects one resource
            # id/revision. The outward handler still returns all candidate IDs.
            first = result["candidates"][0]
            return {**result, "id": first["id"], "revision": first["revision"]}

        result = await call(capture_for_audit, operation="candidate_capture")
        return {"turn_id": result["turn_id"], "source_sha256": result["source_sha256"],
                "candidates": [_summary(row) for row in result["candidates"]]}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def candidate_capture(turn_id: str, content: str, facts: list[str], request_id: str) -> dict:
        """Manually capture proposed facts in the separately configured review queue."""
        return await enqueue(candidate_service.capture, turn_id, content, facts, request_id)

    @server.tool(annotations=ToolAnnotations.model_validate({"readOnlyHint": False}))
    async def candidate_capture_automatic(turn_id: str, content: str, facts: list[str], request_id: str,
                                          expected_consent_actor: str,
                                          expected_consent_version: Annotated[StrictInt, Field(ge=1, le=500)]) -> dict:
        """Capture proposals only under the authenticated writer's exact current explicit grant."""
        return await enqueue(candidate_service.capture_automatic, turn_id, content, facts, request_id,
                             expected_consent_actor=expected_consent_actor,
                             expected_consent_version=expected_consent_version)

    def inspect_with_provenance(candidate_id: str) -> dict[str, Any]:
        row = candidate_service.inspect(candidate_id)
        return {**row, "provenance": public_provenance(
            candidate_service, candidate_service.aggregates.get(candidate_id))}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def candidate_inspect(candidate_id: str) -> dict:
        """Inspect one proposal; content is available only to the write credential.

        Also returns content-free capture provenance (owner, record time, automatic-capture
        consent version and whether the stored source turn still verifies).
        """
        result = await call(inspect_with_provenance, candidate_id, operation="candidate_inspect")
        return {**_inspection(result), "provenance": result["provenance"]}

    def approve_with_vector_receipt(candidate_id: str, confirmed_content_sha256: str, request_id: str,
                                    actor_label: str) -> dict[str, Any]:
        result = candidate_service.approve_authoritative(
            candidate_id, confirmed_content_sha256, authority_store, actor=actor_label, request_id=request_id)
        try:
            receipt = vector_receipt(authority_store, result["authority_memory_id"], result["content"])
        except Exception:  # the commit stands; an unproven vector is reported as absent, never invented
            receipt = None
        return {**result, "vector_receipt": receipt}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def candidate_approve(candidate_id: str, confirmed_content_sha256: str, request_id: str) -> dict:
        """Approve only the exact content confirmed by its SHA-256 digest."""
        result = await call(partial(approve_with_vector_receipt, candidate_id, confirmed_content_sha256,
                                    request_id, current_actor()),
                            operation="candidate_approve")
        return {**_summary(result), "vector_receipt": result["vector_receipt"]}

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def candidate_recover(candidate_id: str, confirmed_content_sha256: str, request_id: str) -> dict:
        """Resume an uncertain promotion using its original review request ID."""
        result = await call(partial(candidate_service.recover_authoritative, candidate_id, confirmed_content_sha256,
                                    authority_store, actor=current_actor(), request_id=request_id),
                           operation="candidate_recover")
        return _summary(result)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False))
    async def candidate_reject(candidate_id: str, request_id: str) -> dict:
        """Reject a pending proposal without promoting it into recall."""
        result = await call(partial(candidate_service.reject, candidate_id, actor=current_actor(), request_id=request_id),
                            operation="candidate_reject")
        return _summary(result)

    @server.tool(annotations=ToolAnnotations.model_validate({"readOnlyHint": False}))
    async def candidate_list(state: CandidateState = "pending",
                             limit: Annotated[StrictInt, Field(ge=1, le=50)] = 20,
                             after: str | None = None) -> dict:
        """List candidate metadata without plaintext; requires the write credential.

        Pass next_after back as after with the same state, even if the page is empty.
        Use candidate_inspect to read the content of a single proposal.
        """
        # The host's fixed usage registry has no candidate_list dimension.
        return await call(candidate_service.list, state, limit, after, operation=None)

    @server.tool(annotations=ToolAnnotations.model_validate({"readOnlyHint": False}))
    async def capture_consent_inspect() -> dict[str, Any]:
        """Inspect consent policy for this configured reviewer identity."""
        return await call(partial(candidate_service.capture_consent_inspect, actor=current_actor()),
                          operation=None)

    @server.tool(annotations=ToolAnnotations.model_validate({"readOnlyHint": False}))
    async def capture_consent_history(limit: Annotated[StrictInt, Field(ge=1, le=500)] = 50) -> dict[str, Any]:
        """Read append-only consent receipts without source content."""
        return await call(partial(candidate_service.capture_consent_history, actor=current_actor(), limit=limit),
                          operation=None)

    @server.tool(annotations=ToolAnnotations.model_validate({"readOnlyHint": False}))
    async def capture_consent_set(state: str, denied_categories: list[str], retention: str,
                                  existing_history: str, source: str, expected_version: StrictInt) -> dict[str, Any]:
        """Record a version-checked capture policy; never erases existing history."""
        return await call(partial(candidate_service.capture_consent_set, actor=current_actor(), state=state,
                                  denied_categories=denied_categories, retention=retention,
                                  existing_history=existing_history, source=source,
                                  expected_version=expected_version), operation="capture_consent_set")

    # Preserve the existing review workflow tuple; MCP tools/list exposes the
    # full tool inventory, including the queue listing and consent controls.
    return ("candidate_capture", "candidate_inspect", "candidate_approve", "candidate_recover",
            "candidate_reject", "capture_consent_inspect", "capture_consent_history", "capture_consent_set")
