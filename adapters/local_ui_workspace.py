"""Explicit dashboard source and review bridge; no generic dispatch surface."""

import hashlib
import time
from http.cookies import SimpleCookie

KNOWLEDGE_READS = frozenset(
    {
        "knowledge_status",
        "source_accounts",
        "source_list",
        "source_inspect",
        "source_refresh_history",
        "source_disconnect_preview",
        "source_account_disconnect_preview",
        "source_documents",
        "source_document",
        "source_search",
        "source_memory_list",
        "source_graph",
        "source_policy_preview",
    }
)
KNOWLEDGE_WRITES = frozenset(
    {
        # This operation does not mutate the source, but only the separate
        # management session may submit local file bytes to the engine.
        "source_upload_preview",
        "source_register",
        "source_upload",
        "source_attach",
        "source_refresh",
        "source_authorize",
        "source_authorization",
        "source_browse",
        "source_disconnect",
        "source_disconnect_apply",
        "source_account_disconnect",
        "source_acl_update",
        "source_access_apply",
        "source_memory_propose",
        "source_memory_review",
        "source_policy_apply",
    }
)
REVIEW_READS = frozenset({"candidate_list", "candidate_inspect", "candidate_explain", "capture_consent_inspect", "candidate_duplicate_groups"})
REVIEW_WRITES = frozenset({"candidate_review_approve", "candidate_reject", "candidate_duplicate_dismiss"})
WORKSPACE_OPERATIONS = KNOWLEDGE_READS | KNOWLEDGE_WRITES | REVIEW_READS | REVIEW_WRITES


def dispatch(handler, body):
    """Origin and browser authentication are established by the parent handler."""
    from .local_ui_errors import SettingsRefusal

    reads, writes = (
        (KNOWLEDGE_READS, KNOWLEDGE_WRITES)
        if handler.path == "/api/knowledge"
        else (REVIEW_READS, REVIEW_WRITES)
    )
    operation, args = body.get("operation"), body.get("args")
    if (
        set(body) != {"operation", "args"}
        or not isinstance(operation, str)
        or operation not in reads | writes
        or not isinstance(args, dict)
        or set(args)
        & {
            "principal",
            "namespace",
            "workspace",
            "agent",
            "deployment",
            "identity",
            "owner_agent",
            "owner_deployment",
        }
    ):
        return handler.send(400, {"error": "invalid workspace request"})
    sid = SimpleCookie(handler.headers.get("Cookie", ""))["pm_session"].value
    key = hashlib.sha256(sid.encode()).hexdigest()
    with handler.server.lock:
        admin = handler.server.admin_sessions.get(key, 0) > time.monotonic()
    if operation in writes and not admin:
        return handler.send(403, {"error": "separate management session required"})
    if not handler.server.slots.acquire(blocking=False):
        return handler.send(503, {"error": "viewer busy"})
    try:
        backend = handler.server.admin_backend if admin else handler.server.backend
        result = backend.workspace(operation, args)
        if not handler.authorized():
            return handler.send(401, {"error": "login required"})
        # A management capability can expire while a provider request is pending.
        # Suppress its result if it no longer belongs to this browser session.
        if admin:
            with handler.server.lock:
                if handler.server.admin_sessions.get(key, 0) <= time.monotonic():
                    return handler.send(403, {"error": "management session expired"})
        if not isinstance(result, dict):
            raise ValueError("invalid workspace response")
        if not admin and operation == "knowledge_status":
            result = dict(
                result,
                capabilities={name: False for name in result.get("capabilities", {})},
            )
        if not admin and operation == "source_accounts":
            result = dict(
                result,
                providers=[
                    dict(provider, capabilities={})
                    for provider in result.get("providers", [])
                ],
                accounts=[
                    dict(account, capabilities={})
                    for account in result.get("accounts", [])
                ],
            )
        from adapters.local_ui_source_auth import bind_google_flow, metadata
        extra = None
        if operation == 'source_authorize' and args.get('provider') == 'google_drive' and result.get('authorization_uri'):
            extra = bind_google_flow(handler, result, key)
        if operation == 'source_authorize' and result.get('state') == 'client_authorize_required' and result.get('provider') in {'google_drive', 'onedrive'}:
            from adapters.local_ui_source_cli import bind
            result = bind(handler, result, key)
        return handler.send(
            200,
            dict(
                result,
                can_manage=bool(admin),
                admin_provisioned=handler.server.admin_backend is not None,
                **metadata(handler),
            ),
            extra,
        )
    except SettingsRefusal as exc:
        return handler.send(
            exc.status,
            {
                "error": "workspace request refused",
                "code": "conflict" if exc.status == 409 else "request_refused",
            },
        )
    except Exception:
        return handler.send(
            503,
            {"error": "workspace backend unavailable; no successful change confirmed"},
        )
    finally:
        if operation in writes:
            for inventory in (handler.server.inventory, handler.server.admin_inventory):
                if inventory is not None:
                    with inventory.lock:
                        inventory.rows = None
                        inventory.loaded = 0
        handler.server.slots.release()
