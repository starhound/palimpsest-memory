"""Nonwaiting shared MCP HTTP request admission; no mutation retries."""

import asyncio
from contextlib import asynccontextmanager
from threading import BoundedSemaphore

import anyio
from starlette.responses import JSONResponse

from adapters.http_admission import (
    validate_body_limit,
    validate_body_timeout,
    validate_worker_limit,
)


class ShutdownAdmissionFlag:
    """Signal-handler flag: assignment only, with no lock acquisition."""

    def __init__(self):
        self._closed = False

    def set(self):
        self._closed = True

    def is_set(self):
        return self._closed


class McpHttpAdmissionMiddleware:
    """Hold one slot for the complete inner HTTP ASGI application lifetime."""

    def __init__(self, app, *, max_requests=32, shutdown_event=None):
        self.app = app
        self.max_requests = validate_worker_limit(max_requests, "max_requests")
        self._requests = BoundedSemaphore(self.max_requests)
        self.shutdown_event = shutdown_event

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if self.shutdown_event is not None and self.shutdown_event.is_set():
            await JSONResponse(
                {"error": {"code": "shutting_down", "message": "request not admitted"}},
                status_code=503,
            )(scope, receive, send)
            return
        if not self._requests.acquire(blocking=False):
            await JSONResponse(
                {"error": {"code": "overloaded", "message": "request not admitted"}},
                status_code=503,
            )(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            self._requests.release()


def install_lifespan_drain(app, *, drain_timeout_ms, drain_execution, logger):
    """Keep the MCP session manager alive for bounded execution and response drain."""
    original_lifespan = app.router.lifespan_context
    active_requests = 0

    class ResponseDrainMiddleware:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            nonlocal active_requests
            if scope['type'] != 'http':
                await self.app(scope, receive, send)
                return
            active_requests += 1
            try:
                await self.app(scope, receive, send)
            finally:
                active_requests -= 1

    app.add_middleware(ResponseDrainMiddleware)

    @asynccontextmanager
    async def lifespan(application):
        async with original_lifespan(application) as state:
            try:
                yield state
            finally:
                deadline = anyio.current_time() + drain_timeout_ms / 1000
                workers_idle = await drain_execution(timeout_ms=drain_timeout_ms)
                # Execution can finish before MCP serializes and sends the result.
                # Keep its session task group alive without a second wait budget.
                if active_requests:
                    with anyio.move_on_after(max(0, deadline - anyio.current_time())):
                        while active_requests:
                            await anyio.sleep(0.01)
                if not workers_idle or active_requests:
                    logger.warning('MCP drain deadline reached; active outcomes remain unknown')

    app.router.lifespan_context = lifespan


class McpBodyAdmissionMiddleware:
    """Buffer a bounded encoded HTTP body before the MCP parser can allocate JSON."""

    def __init__(self, app, *, max_body_bytes=1048576, body_timeout=10.0):
        self.app = app
        self.max_body_bytes = validate_body_limit(max_body_bytes)
        self.body_timeout = validate_body_timeout(body_timeout)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        body = bytearray()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.body_timeout
        while True:
            try:
                message = await asyncio.wait_for(receive(), deadline - loop.time())
                if loop.time() >= deadline:
                    raise TimeoutError
            except (asyncio.TimeoutError, TimeoutError):
                await JSONResponse(
                    {
                        "error": {
                            "code": "body_timeout",
                            "message": "request body deadline exceeded",
                        }
                    },
                    status_code=408,
                )(scope, receive, send)
                return
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(chunk) > self.max_body_bytes - len(body):
                await JSONResponse(
                    {
                        "error": {
                            "code": "body_too_large",
                            "message": "request body exceeds limit",
                        }
                    },
                    status_code=413,
                )(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break
        pending = True

        async def bounded_receive():
            nonlocal pending
            if pending:
                pending = False
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        await self.app(scope, bounded_receive, send)
