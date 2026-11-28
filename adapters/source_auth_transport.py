"""Dedicated secret intake: never put OAuth material through generic dispatch."""

from contextlib import nullcontext

from palimpsest.security import CredentialRegistry

SECRET_PATHS = frozenset(
    {
        "/v1/source-oauth-configure",
        "/v1/source-authorization-complete",
        "/v1/source-oauth-callback",
    }
)


def dispatch_secret(service, path, body, principal):
    CredentialRegistry.require(principal, "admin", service.store.workspace)
    if not service.writes_enabled():
        from palimpsest.service import DegradedReadOnlyError

        raise DegradedReadOnlyError("source management is disabled in read-only mode")
    if not isinstance(body, dict):
        raise ValueError("invalid provider request")
    scope = getattr(service.store, "principal_scope", None)
    with scope(principal) if scope else nullcontext():
        service.store.schema_status()
        if getattr(service, "_extension_checkpoints", False):
            from palimpsest.extension_migrations import validate

            with service.store._connection() as db:
                if not db.in_transaction:
                    db.execute("BEGIN")
                validate(db)
        accounts = service.knowledge._account_service()
        if path == "/v1/source-oauth-configure":
            if body.get("provider") == "onedrive":
                if set(body) != {"provider", "client_id", "tenant"}:
                    raise ValueError("invalid Microsoft provider configuration")
                return accounts.microsoft_login.configure(
                    principal, body["client_id"], body["tenant"]
                )
            if (
                set(body) != {"provider", "client_id", "client_secret", "redirect_uri"}
                or body["provider"] != "google_drive"
            ):
                raise ValueError("invalid provider configuration")
            return accounts.google_login.configure(
                principal,
                body["client_id"],
                body["client_secret"],
                body["redirect_uri"],
            )
        if path == "/v1/source-oauth-callback":
            if set(body) != {"authorization_id", "code", "state"}:
                raise ValueError("invalid provider callback")
            return accounts.google_login.complete(
                principal, body["authorization_id"], body["code"], body["state"]
            )
        if path == "/v1/source-authorization-complete":
            if set(body) - {
                "authorization_id",
                "credential_json",
                "provider_metadata",
            } or not {"authorization_id", "credential_json"} <= set(body):
                raise ValueError("invalid provider authorization")
            return accounts.complete_authorization(
                principal,
                body["authorization_id"],
                body["credential_json"],
                body.get("provider_metadata"),
            )
        raise ValueError("unsupported provider request")


def handle_api_secret(handler):
    from adapters.http_admission import BodyAdmissionError, DispatchOverloaded
    from palimpsest.service import DegradedReadOnlyError

    if not handler._authorized():
        return handler._json(
            401, {"error": {"code": "unauthorized", "message": "unauthorized"}}
        )
    try:
        handler._check_identity_headers()
        CredentialRegistry.require(
            handler.principal, "admin", handler.service.store.workspace
        )
        length = handler.headers.get("Content-Length", "")
        if not length.isdecimal() or len(length) > 8 or not 0 < int(length) <= 16384:
            handler.close_connection = True
            return handler._json(
                413,
                {
                    "error": {
                        "code": "invalid_body",
                        "message": "provider request exceeds limit",
                    }
                },
            )
        if not handler.service.writes_enabled():
            from palimpsest.service import DegradedReadOnlyError

            raise DegradedReadOnlyError(
                "source management is disabled in read-only mode"
            )
        body = handler._read_json_body()
        with handler.server.dispatch_slot("source_authorize"):
            result = dispatch_secret(
                handler.service, handler.path, body, handler.principal
            )
        return handler._json(200, {"result": result})
    except DegradedReadOnlyError as error:
        return handler._json(
            503,
            {
                "error": {
                    "code": error.code,
                    "message": "writes are disabled in read-only mode",
                }
            },
        )
    except PermissionError:
        return handler._json(
            403,
            {"error": {"code": "forbidden", "message": "source management required"}},
        )
    except DispatchOverloaded:
        return handler._json(
            503, {"error": {"code": "overloaded", "message": "request not admitted"}}
        )
    except BodyAdmissionError as error:
        handler.close_connection = True
        return handler._json(
            error.status, {"error": {"code": error.code, "message": error.message}}
        )
    except Exception:
        # Neither credential values nor provider error text may be reflected.
        return handler._json(
            400,
            {
                "error": {
                    "code": "authorization_refused",
                    "message": "provider authorization refused; review setup and try a new sign-in",
                }
            },
        )
