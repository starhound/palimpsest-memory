"""Optional remote-GPU embedding provider.

The provider is an enrichment path only. It is deliberately independent of Store,
authorization, and synchronous retrieval so a model outage cannot make memory reads
unsafe or unavailable.
"""
from __future__ import annotations

import json
import math
import socket
import threading
import time
from dataclasses import dataclass
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import Request

from .vector_adapters import _endpoint, urlopen
from .vector_identity import unit_vector


class EmbeddingProviderError(RuntimeError):
    """The remote provider returned an unusable or unavailable result."""


_MAX_RESPONSE_BYTES = 128 * 1024 * 1024


def _read_response(response, deadline):
    limit = _MAX_RESPONSE_BYTES
    if response.length is not None and response.length > limit:
        raise ValueError('embedding response too large')
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('embedding response deadline elapsed')

    # urllib's HTTPResponse owns a buffered socket reader. Even one bounded
    # read can perform many socket reads (including chunk framing reads), so
    # a socket idle timeout alone cannot enforce a wall-clock deadline.
    try:
        sock = response.fp.raw._sock
    except AttributeError:
        raise OSError('unsupported embedding response transport') from None
    if response.chunked:
        read_chunk_size = response._read_next_chunk_size

        def checked_chunk_size():
            size = read_chunk_size()
            if size < 0:
                raise ValueError('invalid embedding response chunk size')
            return size

        response._read_next_chunk_size = checked_chunk_size
    expired = threading.Event()

    def interrupt():
        expired.set()
        try:
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass  # The response may already have closed the socket.

    timer = threading.Timer(remaining, interrupt)
    timer.daemon = True
    timer.start()
    try:
        raw = bytearray()
        while len(raw) <= limit:
            block = response.read(min(64 * 1024, limit + 1 - len(raw)))
            if expired.is_set() or time.monotonic() >= deadline:
                raise TimeoutError('embedding response deadline elapsed')
            if not block:
                break
            raw.extend(block)
        if len(raw) > limit or response.length not in (None, 0):
            # Unlike unbounded HTTPResponse.read(), read(n) can return short
            # at EOF without raising IncompleteRead for Content-Length bodies.
            raise ValueError('embedding response too large or incomplete')
        return raw
    finally:
        timer.cancel()
        timer.join()


@dataclass(frozen=True)
class EmbeddingBatch:
    model_id: str
    dimension: int
    vectors: tuple[tuple[float, ...], ...]
    normalized: bool = True
    provider: str = "remote-gpu"


class RemoteGPUEmbeddingProvider:
    """Small stdlib-only client for an OpenAI-compatible /embeddings endpoint."""

    def __init__(self, base_url, model_id, *, api_key=None, timeout=10.0,
                 batch_size=32, allow_remote=False, failure_threshold=3,
                 recovery_timeout=30.0):
        self.base_url = _endpoint(base_url, allow_remote)
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("model_id is required")
        if api_key is not None and (not isinstance(api_key, str) or '\r' in api_key or '\n' in api_key):
            raise ValueError('invalid embedding API key')
        if not math.isfinite(float(timeout)) or not 0 < float(timeout) <= 300:
            raise ValueError('timeout must be finite and in (0, 300] seconds')
        if type(batch_size) is not int or not 1 <= batch_size <= 1024:
            raise ValueError('batch_size must be an integer in [1, 1024]')
        if type(failure_threshold) is not int or not 1 <= failure_threshold <= 100:
            raise ValueError('failure_threshold must be an integer in [1, 100]')
        if (not math.isfinite(float(recovery_timeout))
                or not 0 < float(recovery_timeout) <= 3600):
            raise ValueError('recovery_timeout must be finite and in (0, 3600] seconds')
        self.model_id = model_id
        self.api_key = api_key
        self.timeout = float(timeout)
        self.batch_size = int(batch_size)
        self._dimension = None
        self.failure_threshold = failure_threshold
        self.recovery_timeout = float(recovery_timeout)
        self._lock = threading.Lock()
        self._state = 'closed'
        self._generation = 0
        self._retry_at = 0.0
        self._consecutive_failures = 0
        self._successful_requests = 0
        self._failed_requests = 0
        self._skipped_requests = 0
        self._last_failure = None

    @classmethod
    def from_environment(cls, *, base_url=None, model_id=None, timeout=10.0,
                         batch_size=32, allow_remote=False, environ=None,
                         failure_threshold=3, recovery_timeout=30.0):
        """Build a provider from environment configuration without persisting secrets.

        The API key is read only when the provider is constructed. A remote GPU
        endpoint must be configured explicitly; there is no local-model fallback.
        """
        import os
        env = os.environ if environ is None else environ
        allow_remote = allow_remote or env.get("REMOTE_GPU_EMBEDDING_ALLOW_REMOTE", env.get("PALIMPSEST_EMBEDDING_ALLOW_REMOTE", "")).strip().lower() in {"1", "true", "yes"}
        configured_url = base_url or env.get("REMOTE_GPU_EMBEDDING_URL")
        if not configured_url:
            raise ValueError("REMOTE_GPU_EMBEDDING_URL is required")
        return cls(
            configured_url,
            model_id or env.get("REMOTE_GPU_EMBEDDING_MODEL"),
            api_key=env.get("REMOTE_GPU_API_KEY"),
            timeout=timeout,
            batch_size=batch_size,
            allow_remote=allow_remote,
            failure_threshold=failure_threshold,
            recovery_timeout=recovery_timeout,
        )

    @property
    def metadata(self):
        with self._lock:
            return {"model_id": self.model_id, "provider": "remote-gpu",
                    "normalized": True, "dimension": self._dimension}

    @property
    def circuit_status(self):
        """Content-free process-local snapshot; no endpoint, key or input text."""
        with self._lock:
            return {'state': self._state,
                    'consecutive_failures': self._consecutive_failures,
                    'failure_threshold': self.failure_threshold,
                    'recovery_timeout': self.recovery_timeout,
                    'request_timeout': self.timeout,
                    'retry_after': max(0.0, self._retry_at - time.monotonic())
                                   if self._state == 'open' else 0.0,
                    'successful_requests': self._successful_requests,
                    'failed_requests': self._failed_requests,
                    'skipped_requests': self._skipped_requests,
                    'last_failure': self._last_failure}

    def _admit_request(self):
        with self._lock:
            if self._state == 'open' and time.monotonic() >= self._retry_at:
                self._state = 'half-open'
                return self._generation
            if self._state != 'closed':
                self._skipped_requests += 1
                raise EmbeddingProviderError('embedding provider circuit open')
            return self._generation

    def _finish_request(self, generation, failure=None):
        with self._lock:
            if failure is None:
                self._successful_requests += 1
            else:
                self._failed_requests += 1
            # Requests admitted before opening cannot close/reopen a newer epoch.
            if generation != self._generation:
                return
            if failure is None:
                self._state = 'closed'
                self._consecutive_failures = 0
                self._last_failure = None
                return
            self._consecutive_failures += 1
            self._last_failure = failure
            if (self._state == 'half-open'
                    or self._consecutive_failures >= self.failure_threshold):
                self._state = 'open'
                self._retry_at = time.monotonic() + self.recovery_timeout
                self._generation += 1

    def embed(self, texts):
        values = list(texts)
        if not values or any(not isinstance(text, str) or not text for text in values):
            raise ValueError("texts must be a non-empty sequence of non-empty strings")
        vectors = []
        for start in range(0, len(values), self.batch_size):
            vectors.extend(self._request(values[start:start + self.batch_size]))
        return EmbeddingBatch(self.model_id, self._dimension, tuple(vectors))

    def _request(self, texts):
        generation = self._admit_request()
        try:
            vectors = self._fetch(texts)
        except EmbeddingProviderError as exc:
            self._finish_request(generation, str(exc))
            raise
        self._finish_request(generation)
        return vectors

    def _fetch(self, texts):
        payload = json.dumps({"model": self.model_id, "input": texts}).encode()
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        request = Request(self.base_url + "/embeddings", data=payload, headers=headers, method="POST")
        deadline = time.monotonic() + self.timeout
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = _read_response(response, deadline)
        except HTTPError as exc:
            exc.close()
            raise EmbeddingProviderError("embedding provider request failed") from None
        except (OSError, ValueError, HTTPException):
            raise EmbeddingProviderError("embedding provider request failed") from None
        try:
            document = json.loads(raw)
            if document.get('model', self.model_id) != self.model_id:
                raise ValueError('embedding response model mismatch')
            rows = sorted(document["data"], key=lambda row: row["index"])
            if ([row['index'] for row in rows] != list(range(len(texts)))
                    or any(type(row['index']) is not int for row in rows)):
                raise ValueError('embedding response indices mismatch')
            vectors = [unit_vector(row['embedding']) for row in rows]
            dimension = len(vectors[0])
            if any(len(vector) != dimension for vector in vectors):
                raise ValueError('embedding response dimension mismatch')
            with self._lock:
                if self._dimension is not None and dimension != self._dimension:
                    raise ValueError('embedding response dimension mismatch')
                self._dimension = dimension
        except (KeyError, IndexError, TypeError, ValueError, AttributeError, OverflowError):
            raise EmbeddingProviderError("embedding provider returned invalid data") from None
        return vectors
