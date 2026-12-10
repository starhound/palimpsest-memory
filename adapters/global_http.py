#!/usr/bin/env python3
"""Authenticated loopback JSON API using the canonical Service contract."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from threading import RLock

from adapters.http_admission import (
    BodyAdmissionError,
    BodyReadTimeout,
    BodyTooLarge,
    BoundedHTTPServer,
    DispatchOverloaded,
    validate_body_limit,
    validate_body_timeout,
    validate_worker_limit,
)
from contracts.operations import ContractError
from palimpsest import lifecycle_activity
from palimpsest.service import Service

# Preserve the historical constructor import without restoring unbounded threads.
ThreadingHTTPServer = BoundedHTTPServer
_COLLECTION_LOCK = RLock()

_FORBIDDEN_FIELDS = {
    "namespace",
    "workspace",
    "identity",
    "principal",
    "agent",
    "deployment",
    "owner_agent",
    "owner_deployment",
}
_SEARCH_SCOPE_METADATA_HEADER = "X-Palimpsest-Response-Metadata"
_SEARCH_SCOPE_METADATA_VERSION = "effective-search-scope-v1"

_OVERLOADED_BODY = b'{"error":{"code":"overloaded","message":"request not admitted"}}'
_OVERLOADED_RESPONSE = (
    b"HTTP/1.1 503 Service Unavailable\r\n"
    b"Content-Type: application/json\r\n"
    b"Connection: close\r\nContent-Length: "
    + str(len(_OVERLOADED_BODY)).encode("ascii")
    + b"\r\n\r\n"
    + _OVERLOADED_BODY
)


class _ShutdownFlag:
    """A signal-stack-safe flag: setting and reading it only touches a bool."""

    def __init__(self):
        self.value = False

    def set(self):
        self.value = True

    def is_set(self):
        return self.value


class _GracefulGlobalHTTPServer(BoundedHTTPServer):
    """Bounded listener with lock-free signal fence and normal-thread drain."""

    def __init__(self, *args, shutdown_flag=None, **kwargs):
        self.shutdown_flag = shutdown_flag or _ShutdownFlag()
        self._active_condition = threading.Condition()
        self._active_requests = 0
        super().__init__(*args, **kwargs)

    @staticmethod
    def _reject_new_request(request, server):
        try:
            request.settimeout(0.1)
            request.sendall(_OVERLOADED_RESPONSE)
        except OSError:
            pass
        finally:
            server.shutdown_request(request)

    def process_request(self, request, client_address):
        if self.shutdown_flag.is_set():
            self._reject_new_request(request, self)
            return
        if not self._workers.acquire(blocking=False):
            self._reject_new_request(request, self)
            return
        with self._active_condition:
            self._active_requests += 1
        # A signal may set the plain flag between the first check and this
        # normal-flow boundary. Reject that not-yet-started handler as well.
        if self.shutdown_flag.is_set():
            self._workers.release()
            self._finish_active_request()
            self._reject_new_request(request, self)
            return
        try:
            # Bypass BoundedHTTPServer.process_request because the worker slot
            # and active count have already been acquired above.
            super(BoundedHTTPServer, self).process_request(request, client_address)
        except BaseException:
            self._workers.release()
            self._finish_active_request()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._finish_active_request()

    def _finish_active_request(self):
        with self._active_condition:
            self._active_requests -= 1
            self._active_condition.notify_all()

    def wait_for_active_requests(self, timeout):
        deadline = time.monotonic() + timeout
        with self._active_condition:
            while self._active_requests:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._active_condition.wait(remaining)
        return True

    @property
    def active_requests(self):
        with self._active_condition:
            return self._active_requests


def _validate_shutdown_timeout(value):
    if (type(value) not in (int, float) or not 0 <= value <= 300
            or not float(value) < float("inf")):
        raise ValueError("shutdown_timeout must be finite seconds from 0 to 300")
    return float(value)


class APIHandler(BaseHTTPRequestHandler):
    service = None
    token = ""
    principal = None
    validation_only = False

    def _json(self, status, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _dispatch(self, operation, args, *, include_search_scope=False):
        with self.server.dispatch_slot(operation):
            if include_search_scope:
                return self.service.dispatch_with_search_scope(
                    operation, args, principal=self.principal
                )
            return self.service.dispatch(operation, args, principal=self.principal)

    def _authorized(self):
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        try:
            self.principal = self.security.authenticate(header[7:])
            return True
        except Exception:
            try:
                self.server.graph_activity.invalidate_token(header[7:])
            except Exception:
                pass  # Optional session cleanup must not replace authentication refusal.
            return False

    def _check_identity_headers(self):
        for name, value in [
            ("X-Palimpsest-Agent", self.principal.agent),
            ("X-Palimpsest-Deployment", self.principal.deployment),
            ("X-Palimpsest-Workspace", self.principal.workspace),
        ]:
            supplied = self.headers.get(name)
            if supplied is not None and supplied != value:
                raise PermissionError("identity header mismatch")

    def do_GET(self):
        if self.path != "/v1/health":
            self._json(404, {"error": {"code": "not_found", "message": "not found"}})
            return
        if not self._authorized():
            self._json(
                401, {"error": {"code": "unauthorized", "message": "unauthorized"}}
            )
            return
        try:
            self._check_identity_headers()
            self._json(
                200, self._dispatch("health", {})
            )
        except DispatchOverloaded:
            self._json(503, {"error": {"code": "overloaded", "message": "request not admitted"}})
        except PermissionError as exc:
            self._json(403, {"error": {"code": "forbidden", "message": str(exc)}})

    def _read_json_body(self):
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or self.headers.get_all("Transfer-Encoding"):
            raise BodyAdmissionError()
        value = lengths[0].strip(" \t")
        if not 1 <= len(value) <= 8 or not value.isascii() or not value.isdecimal():
            raise BodyAdmissionError()
        length = int(value)
        if length < 1:
            raise BodyAdmissionError()
        if length > self.server.max_body_bytes:
            raise BodyTooLarge()
        if self.path in ("/v1/graph-activity", "/v1/collection-activity") and length > 16384:
            raise BodyTooLarge()
        deadline = time.monotonic() + self.server.body_timeout
        previous_timeout = self.connection.gettimeout()
        raw = bytearray()
        try:
            while len(raw) < length:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BodyReadTimeout()
                self.connection.settimeout(remaining)
                try:
                    block = self.rfile.read1(length - len(raw))
                except TimeoutError:
                    raise BodyReadTimeout() from None
                if time.monotonic() >= deadline:
                    raise BodyReadTimeout()
                if not block:
                    break
                raw.extend(block)
        finally:
            self.connection.settimeout(previous_timeout)
        if len(raw) != length:
            raise BodyAdmissionError()
        return json.loads(raw)

    def do_POST(self):
        if self.validation_only and self.path != "/v1/dispatch":
            self._json(404, {"error": {"code": "not_found", "message": "not found"}})
            return
        from adapters.source_auth_transport import SECRET_PATHS, handle_api_secret
        if self.path in SECRET_PATHS:
            return handle_api_secret(self)
        if self.path not in ("/v1/dispatch", "/v1/graph-activity", "/v1/collection-activity"):
            self._json(404, {"error": {"code": "not_found", "message": "not found"}})
            return
        if not self._authorized():
            self._json(
                401, {"error": {"code": "unauthorized", "message": "unauthorized"}}
            )
            return
        diagnostic = False
        activity_state = None
        activity_mode = None
        args = None
        request_observation_attempted = False
        try:
            self._check_identity_headers()
            if (not self.service.writes_enabled()
                    and self.path in {"/v1/collection-activity", "/v1/graph-activity"}):
                self._json(503, {"error": {"code": "degraded_read_only",
                                             "message": "activity endpoints are unavailable in read-only mode"}})
                return
            body = self._read_json_body()
            response_metadata = self.headers.get(_SEARCH_SCOPE_METADATA_HEADER)
            if response_metadata is not None and self.path != "/v1/dispatch":
                raise ContractError(
                    "unsupported response metadata request",
                    code="unsupported_response_metadata",
                )
            if self.path == "/v1/collection-activity":
                from palimpsest.collection_stream import CollectionStreams
                if not hasattr(self.server, "collection_streams"):
                    with _COLLECTION_LOCK:
                        if not hasattr(self.server, "collection_streams"):
                            self.server.collection_streams = CollectionStreams(self.service)
                result = self.server.collection_streams.execute(body, self.principal, self.headers.get("Authorization", "")[7:])
                self._json(200, {"result":result})
                return
            if self.path == "/v1/graph-activity":
                try:
                    result = self.server.graph_activity.execute(
                        body, self.principal, self.headers.get("Authorization", "")[7:]
                    )
                except KeyError:
                    self._json(
                        404,
                        {
                            "error": {
                                "code": "not_found",
                                "message": "graph subscription not found",
                            }
                        },
                    )
                    return
                self._json(200, {"result": result})
                return
            if not isinstance(body, dict) or "operation" not in body:
                raise ContractError("operation is required", code="missing_operation")
            if self.validation_only and body["operation"] not in ("health", "inspect"):
                raise PermissionError("operation is not available during validation")
            diagnostic = body["operation"] == "retrieval_diagnostics"
            args = body.get("args", {})
            if isinstance(args, dict) and _FORBIDDEN_FIELDS.intersection(args):
                raise PermissionError(
                    "caller scope and identity fields are server-bound"
                )
            include_search_scope = response_metadata is not None
            if include_search_scope and (
                response_metadata != _SEARCH_SCOPE_METADATA_VERSION
                or body["operation"] != "search_hybrid"
            ):
                raise ContractError(
                    "unsupported response metadata request",
                    code="unsupported_response_metadata",
                )
            activity_mode = self.headers.get("X-Palimpsest-Activity")
            if activity_mode not in (None, "lifecycle-v1"):
                raise ContractError(
                    "unsupported activity mode", code="invalid_activity_mode"
                )
            with lifecycle_activity.capture(
                activity_mode == "lifecycle-v1"
                or body["operation"] in ("correct", "forget")
            ) as activity_state:
                if include_search_scope:
                    dispatched = self._dispatch(
                        body["operation"], args, include_search_scope=True
                    )
                else:
                    # Preserve the historical two-argument override contract
                    # for handlers and test instrumentation on ordinary calls.
                    dispatched = self._dispatch(body["operation"], args)
                if include_search_scope:
                    result, effective_search_scope = dispatched
                else:
                    result = dispatched
            if self.service.writes_enabled() and body["operation"] == "brain_map":
                try:
                    self.server.graph_activity.publish(self.principal, args, result)
                except Exception:
                    pass  # Optional telemetry cannot break a successful graph read.
            if self.service.writes_enabled() and body["operation"] == "search":
                try:
                    self.server.graph_activity.publish_search(
                        self.principal, args, result
                    )
                except Exception:
                    pass  # Optional evidence observation cannot fail a successful read.
            if self.service.writes_enabled():
                try:
                    self.server.graph_activity.publish_mutation(
                        self.principal, activity_state, result
                    )
                except Exception:
                    pass  # Post-commit telemetry cannot fail or retry a successful mutation.
                request_observation_attempted = True
                try:
                    self.server.graph_activity.publish_request(
                        self.principal, activity_state, args, "returned"
                    )
                except Exception:
                    pass  # Admission observation cannot invite mutation retries.
            payload = {"result": result}
            if include_search_scope:
                payload["effective_search_scope"] = effective_search_scope
            if activity_mode == "lifecycle-v1":
                lifecycle_activity.attach(payload, activity_state, "returned")
            self._json(200, payload)
        except Exception as exc:
            # Preserve status classification, but never trust diagnostic error
            # text or provider-supplied codes (including DiagnosticError).
            # Store/Service already own rollback and the single audit attempt.
            if isinstance(exc, BodyAdmissionError):
                self.close_connection = True
                status = exc.status
            elif isinstance(exc, DispatchOverloaded):
                status = 503
            elif isinstance(exc, PermissionError):
                status = (
                    getattr(exc, "status", 403)
                    if self.path in ("/v1/graph-activity", "/v1/collection-activity")
                    else 403
                )
            elif isinstance(exc, ContractError):
                status = getattr(exc, "status", 400)
            elif isinstance(exc, (KeyError, ValueError, TypeError)):
                status = 400
            else:
                status = 500
            if isinstance(exc, BodyAdmissionError):
                error = {"code": exc.code, "message": exc.message}
            elif isinstance(exc, DispatchOverloaded):
                error = {"code": "overloaded", "message": "request not admitted"}
            elif self.path in ("/v1/graph-activity", "/v1/collection-activity"):
                error = {
                    "code": "graph_subscription_failed",
                    "message": "graph subscription request refused",
                }
            elif diagnostic:
                error = {
                    "code": "diagnostic_failed",
                    "message": "retrieval diagnostics failed; no counts available",
                }
            elif isinstance(exc, PermissionError):
                error = {"code": getattr(exc, "code", "forbidden"), "message": str(exc)}
            elif isinstance(exc, ContractError):
                from palimpsest.search_pagination import CursorError
                error = (exc.as_error() if isinstance(exc, CursorError)
                         else {"code": exc.code, "message": str(exc)})
            elif status == 400:
                error = {"code": "invalid_request", "message": str(exc)}
            else:
                error = {"code": "internal_error", "message": "internal server error"}
            if (self.service.writes_enabled() and not request_observation_attempted
                    and not isinstance(exc, (DispatchOverloaded, BodyAdmissionError))):
                request_observation_attempted = True
                try:
                    self.server.graph_activity.publish_request(
                        self.principal, activity_state, args, "failed"
                    )
                except Exception:
                    pass  # Keep the original refusal even when the optional sink fails.
            payload = {"error": error}
            if activity_mode == "lifecycle-v1":
                lifecycle_activity.attach(payload, activity_state, "failed")
            self._json(status, payload)

    def log_message(self, *args):
        return


def _check_validation_snapshot(db) -> None:
    """Refuse WAL and pending journal state before SQLite can open the copy."""
    path = Path(db).absolute()
    if path.resolve(strict=True) != path:
        raise ValueError("validation requires a canonical isolated SQLite snapshot path")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("validation requires a regular SQLite snapshot")
        header = os.read(fd, 20)
    finally:
        os.close(fd)
    # SQLite header bytes 18/19 are write/read format (1=rollback, 2=WAL).
    if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise ValueError("validation requires a rollback-journal SQLite snapshot")
    if any(os.path.lexists(str(path) + suffix) for suffix in ("-journal", "-wal", "-shm")):
        raise ValueError("validation refuses a SQLite snapshot with journal sidecars")


def serve(
    db, host, port, token, agent=None, deployment=None, workspace=None, *, max_workers=32, max_read_workers=16, max_write_workers=4, max_body_bytes=1048576, body_timeout=10.0, shutdown_flag=None, validation_only=False,
):
    """Open the HTTP service; validation only accepts quiesced disposable copies."""
    validate_body_timeout(body_timeout)
    validate_body_limit(max_body_bytes)
    validate_worker_limit(max_workers)
    validate_worker_limit(max_read_workers, "max_read_workers")
    validate_worker_limit(max_write_workers, "max_write_workers")
    configured_workspace = workspace or os.environ.get("PALIMPSEST_WORKSPACE", "global")
    configured_namespace = os.environ.get(
        "PALIMPSEST_NAMESPACE", "cloud-hermes/default"
    )
    open_options = {}
    if validation_only:
        if host != "127.0.0.1":
            raise ValueError("validation requires the isolated IPv4 loopback listener")
        _check_validation_snapshot(db)
        open_options = {"initialize": False, "force_read_only": True}
    service = Service.open_database(
        db, namespace=configured_namespace, workspace=configured_workspace,
        require_principal=True, **open_options,
    )
    store = service.store
    # Safe compatibility migration: the existing deployment token is imported once
    # as an admin credential, then all requests authenticate through the registry.
    with store._connection() as conn:
        has_credentials = (
            conn.execute("SELECT 1 FROM credentials LIMIT 1").fetchone() is not None
        )
    if token and not has_credentials and not store.read_only:
        service.security.provision(
            agent or os.environ.get("PALIMPSEST_AGENT", "codex"),
            deployment or os.environ.get("PALIMPSEST_DEPLOYMENT", "remote"),
            configured_workspace,
            "admin",
            token=token,
        )
    elif store.read_only and not has_credentials:
        raise RuntimeError('degraded read-only mode requires existing credentials')
    # Each listener owns authentication, Service and its ephemeral subscriptions.
    handler = type(
        "BoundAPIHandler",
        (APIHandler,),
        {"service": service, "security": service.security, "validation_only": validation_only},
    )
    srv = _GracefulGlobalHTTPServer(
        (host, port), handler, max_workers=max_workers,
        max_read_workers=max_read_workers, max_write_workers=max_write_workers,
        max_body_bytes=max_body_bytes, body_timeout=body_timeout,
        shutdown_flag=shutdown_flag,
    )
    from palimpsest.graph_activity import GraphActivitySubscriptions

    srv.graph_activity = GraphActivitySubscriptions(service)
    return srv


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="~/.local/share/palimpsest/memory.sqlite3")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=15400)
    ap.add_argument("--token", default=os.environ.get("PALIMPSEST_TOKEN", ""))
    ap.add_argument(
        "--max-workers", type=int, default=32,
        help="HTTP handler-slot ceiling (1-256; no application waiting queue)",
    )
    ap.add_argument("--max-read-workers", type=int, default=16,
                    help="authenticated read dispatch-slot ceiling (1-256; zero waiting queue)")
    ap.add_argument("--max-write-workers", type=int, default=4,
                    help="authenticated mutation dispatch-slot ceiling (1-256; zero waiting queue)")
    ap.add_argument("--max-body-bytes", type=int, default=1048576,
                    help="JSON HTTP body-byte ceiling (1-16777216; default 1048576)")
    ap.add_argument("--body-timeout", type=float, default=10.0,
                    help="total admitted-body read seconds (0.05-300; default 10)")
    ap.add_argument(
        "--shutdown-timeout", type=float, default=5.0,
        help="maximum seconds to drain admitted HTTP handlers on SIGINT/SIGTERM (0-300; default 5)",
    )
    a = ap.parse_args()
    try:
        validate_body_timeout(a.body_timeout)
        validate_body_limit(a.max_body_bytes)
        validate_worker_limit(a.max_workers)
        validate_worker_limit(a.max_read_workers, "max_read_workers")
        validate_worker_limit(a.max_write_workers, "max_write_workers")
        shutdown_timeout = _validate_shutdown_timeout(a.shutdown_timeout)
    except ValueError as exc:
        ap.error(str(exc))
    db = os.path.expanduser(a.db)
    if not a.token:
        raise SystemExit("PALIMPSEST_TOKEN or --token is required")
    shutdown_flag = _ShutdownFlag()
    server = serve(
        db, a.host, a.port, a.token, max_workers=a.max_workers,
        max_read_workers=a.max_read_workers, max_write_workers=a.max_write_workers,
        max_body_bytes=a.max_body_bytes, body_timeout=a.body_timeout,
        shutdown_flag=shutdown_flag,
    )
    scheduler = None
    scheduler_stopped = False
    serving_thread = None
    serve_errors = []
    previous_handlers = {}
    server_closed = False

    def request_shutdown(_signum, _frame):
        # Python runs signal handlers on the main thread. This plain assignment
        # is the only work done here; queue and condition locks are acquired by
        # normal control flow after the handler returns.
        shutdown_flag.set()

    def serve_forever():
        try:
            server.serve_forever(poll_interval=0.05)
        except BaseException as exc:
            serve_errors.append(exc)
            shutdown_flag.set()

    try:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, request_shutdown)
        if not server.RequestHandlerClass.service.store.read_only:
            from palimpsest.source_refresh import start_source_refresh
            scheduler = start_source_refresh(server.RequestHandlerClass.service)
        serving_thread = threading.Thread(
            target=serve_forever, name="palimpsest-global-http-listener", daemon=True,
        )
        serving_thread.start()
        while serving_thread.is_alive() and not shutdown_flag.is_set():
            serving_thread.join(0.05)
        if shutdown_flag.is_set():
            drain_deadline = time.monotonic() + shutdown_timeout
            # BaseServer.shutdown must run outside serve_forever's thread.
            server.shutdown()
            serving_thread.join()
            # Close the listening socket before draining handlers so clients
            # cannot accumulate in the kernel backlog during shutdown.
            server.server_close()
            server_closed = True
            if scheduler is not None:
                scheduler.stop()
                scheduler_stopped = True
            remaining = max(0.0, drain_deadline - time.monotonic())
            if not server.wait_for_active_requests(remaining):
                logging.getLogger(__name__).warning(
                    "global HTTP shutdown drain timed out with %d active handler(s); "
                    "completed writes may have unknown client outcomes; no retries were attempted",
                    server.active_requests,
                )
        if serve_errors:
            raise serve_errors[0]
    finally:
        shutdown_flag.set()
        if serving_thread is not None and serving_thread.is_alive():
            server.shutdown()
            serving_thread.join()
        if scheduler is not None:
            if not scheduler_stopped:
                scheduler.stop()
        if not server_closed:
            server.server_close()
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)


if __name__ == "__main__":
    main()
