"""Bound request threads before creating handlers; there is no application queue."""

import math
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from threading import BoundedSemaphore

from contracts.operations import REGISTRY, resolve

_BODY = b'{"error":{"code":"overloaded","message":"request not admitted"}}'
_OVERLOADED = (
    b"HTTP/1.1 503 Service Unavailable\r\n"
    b"Content-Type: application/json\r\n"
    b"Connection: close\r\nContent-Length: "
    + str(len(_BODY)).encode("ascii")
    + b"\r\n\r\n"
    + _BODY
)


def validate_worker_limit(value, name="max_workers"):
    if type(value) is not int or not 1 <= value <= 256:
        raise ValueError(f"{name} must be an integer from 1 to 256")
    return value


def validate_body_limit(value):
    if type(value) is not int or not 1 <= value <= 16777216:
        raise ValueError("max_body_bytes must be an integer from 1 to 16777216")
    return value


def validate_body_timeout(value):
    if (
        type(value) not in (int, float)
        or not 0.05 <= value <= 300
        or not math.isfinite(value)
    ):
        raise ValueError("body_timeout must be finite seconds from 0.05 to 300")
    return float(value)


class BodyAdmissionError(Exception):
    """Fixed outward framing refusal before any Service dispatch."""

    status = 400
    code = "invalid_body"
    message = "invalid request body framing"


class BodyTooLarge(BodyAdmissionError):
    status = 413
    code = "body_too_large"
    message = "request body exceeds limit"


class BodyReadTimeout(BodyAdmissionError):
    status = 408
    code = "body_timeout"
    message = "request body deadline exceeded"


class DispatchOverloaded(Exception):
    """No Service call was made for this authenticated dispatch attempt."""


class BoundedHTTPServer(ThreadingHTTPServer):
    def __init__(
        self,
        address,
        handler,
        *,
        max_workers=32,
        max_read_workers=16,
        max_write_workers=4,
        max_body_bytes=1048576,
        body_timeout=10.0,
    ):
        self.body_timeout = validate_body_timeout(body_timeout)
        self.max_body_bytes = validate_body_limit(max_body_bytes)
        self.max_workers = validate_worker_limit(max_workers)
        self.max_read_workers = validate_worker_limit(
            max_read_workers, "max_read_workers"
        )
        self.max_write_workers = validate_worker_limit(
            max_write_workers, "max_write_workers"
        )
        self._reads = BoundedSemaphore(max_read_workers)
        self._writes = BoundedSemaphore(max_write_workers)
        self._workers = BoundedSemaphore(max_workers)
        super().__init__(address, handler)

    @contextmanager
    def dispatch_slot(self, operation):
        workers = self._writes if REGISTRY[resolve(operation)].mutating else self._reads
        if not workers.acquire(blocking=False):
            raise DispatchOverloaded()
        try:
            yield
        finally:
            workers.release()

    def process_request(self, request, client_address):
        if not self._workers.acquire(blocking=False):
            try:
                # Overflow must not block the accept loop on a non-reading peer.
                request.settimeout(0.1)
                request.sendall(_OVERLOADED)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._workers.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._workers.release()
