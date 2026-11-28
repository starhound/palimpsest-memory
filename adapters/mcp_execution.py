"""Execution boundary for synchronous MCP functions; tool contracts stay intact."""

import inspect
import os
import threading
from collections import deque
from functools import wraps

import anyio

_EXECUTION_REFUSAL = "execution not admitted; no tool invocation"
_READ_EXECUTION_REFUSAL = "read not admitted; caller may retry; no tool invocation"


def execution_limits():
    """Read strict startup-only server quotas; never expose supplied values."""
    limits = []
    for name, default in (("WORKERS", 32), ("READS", 16), ("WRITES", 4)):
        raw = os.environ.get("PALIMPSEST_MCP_EXECUTION_" + name, str(default))
        if (
            not raw
            or len(raw) > 3
            or not raw.isascii()
            or not raw.isdecimal()
            or not 1 <= int(raw) <= 256
            or str(int(raw)) != raw
        ):
            raise ValueError("invalid MCP execution limits; require integers 1-256")
        limits.append(int(raw))
    workers, reads, writes = limits
    if reads > workers or writes > workers:
        raise ValueError("invalid MCP execution limits; lanes exceed shared workers")
    return workers, reads, writes


def read_queue_limits():
    """Snapshot bounded opt-in queue settings before serving or opening a DB."""
    limits = []
    for name, default, minimum, maximum in (
        ("READ_QUEUE", 0, 0, 256),
        ("READ_QUEUE_TIMEOUT_MS", 1000, 1, 30000),
    ):
        raw = os.environ.get("PALIMPSEST_MCP_EXECUTION_" + name, str(default))
        if (
            not raw
            or len(raw) > 5
            or not raw.isascii()
            or not raw.isdecimal()
            or not minimum <= int(raw) <= maximum
            or str(int(raw)) != raw
        ):
            raise ValueError("invalid MCP read queue limits; check bounded integers")
        limits.append(int(raw))
    return tuple(limits)


def write_queue_limits():
    """Snapshot bounded opt-in queue settings before serving or opening a DB."""
    limits = []
    for name, default, minimum, maximum in (
        ("WRITE_QUEUE", 0, 0, 256),
        ("WRITE_QUEUE_TIMEOUT_MS", 1000, 1, 30000),
    ):
        raw = os.environ.get("PALIMPSEST_MCP_EXECUTION_" + name, str(default))
        if (
            not raw
            or len(raw) > 5
            or not raw.isascii()
            or not raw.isdecimal()
            or not minimum <= int(raw) <= maximum
            or str(int(raw)) != raw
        ):
            raise ValueError("invalid MCP write queue limits; check bounded integers")
        limits.append(int(raw))
    return tuple(limits)


def validate_drain_timeout(timeout_ms):
    if type(timeout_ms) is not int or not 0 <= timeout_ms <= 30000:
        raise ValueError("invalid MCP drain deadline; require integer 0-30000 ms")


class ReadQueue:
    """Bounded FIFO async waiters; no waiting thread or reserved worker slot."""

    def __init__(self, capacity, timeout_ms):
        self.capacity = capacity
        self.timeout = timeout_ms / 1000
        self._pending = deque()
        self._lock = threading.Lock()
        self._closed = False
        self._active = 0

    @staticmethod
    def _try(slots, lane):
        if not slots.acquire(blocking=False):
            return False
        if not lane.acquire(blocking=False):
            slots.release()
            return False
        return True

    def close(self):
        """Terminal admission fence; active workers keep their real occupancy."""
        with self._lock:
            self._closed = True
            waiters = tuple(self._pending)
        for waiter in waiters:
            self._notify_waiter(waiter)

    def finished(self):
        with self._lock:
            self._active -= 1
        self.notify()

    def idle(self):
        with self._lock:
            return self._active == 0

    def notify(self):
        with self._lock:
            waiter = self._pending[0] if self._pending else None
        if waiter is not None:
            self._notify_waiter(waiter)

    @staticmethod
    def _notify_waiter(waiter):
        event = waiter["event"]
        # Worker completion must not turn a committed result into a failure if
        # its former async loop has already shut down. Deadline still bounds
        # waiters when a notification cannot be delivered.
        try:
            if threading.get_ident() == waiter["thread"]:
                event.set()
            else:
                anyio.from_thread.run_sync(event.set)
        except (Exception, waiter["cancel_type"]):
            pass

    async def acquire(self, slots, lane, *, refusal_message=_EXECUTION_REFUSAL):
        from mcp.server.fastmcp.exceptions import ToolError

        with self._lock:
            if self._closed:
                raise ToolError(refusal_message)
            if not self._pending and self._try(slots, lane):
                self._active += 1
                return
            if len(self._pending) >= self.capacity:
                raise ToolError(refusal_message)
            waiter = {
                "event": anyio.Event(),
                "thread": threading.get_ident(),
                "cancel_type": anyio.get_cancelled_exc_class(),
            }
            self._pending.append(waiter)
        try:
            with anyio.fail_after(self.timeout):
                while True:
                    with self._lock:
                        if self._closed:
                            raise ToolError(refusal_message)
                        if self._pending[0] is waiter and self._try(slots, lane):
                            self._pending.popleft()
                            self._active += 1
                            break
                        event = waiter["event"]
                    await event.wait()
                    with self._lock:
                        waiter["event"] = anyio.Event()
        except TimeoutError:
            raise ToolError(refusal_message) from None
        finally:
            with self._lock:
                if waiter in self._pending:
                    self._pending.remove(waiter)
            self.notify()


def offload(
    fn,
    slots,
    lane=None,
    read_queue=None,
    queued_read=False,
    write_queue=None,
    queued_write=False,
    retry_safe_refusal=False,
):
    if inspect.iscoroutinefunction(fn):
        return fn

    @wraps(fn)
    async def threaded(*args, **kwargs):
        from mcp.server.fastmcp.exceptions import ToolError

        refusal_message = (
            _READ_EXECUTION_REFUSAL if retry_safe_refusal else _EXECUTION_REFUSAL
        )
        queue = read_queue if queued_read else write_queue if queued_write else None
        if queue is not None:
            await queue.acquire(slots, lane, refusal_message=refusal_message)
        else:
            if not slots.acquire(blocking=False):
                raise ToolError(refusal_message)
            if lane is not None and not lane.acquire(blocking=False):
                slots.release()
                raise ToolError(refusal_message)

        def release():
            if lane is not None:
                lane.release()
            slots.release()
            if queue is not None:
                queue.finished()
            for waiting_queue in (read_queue, write_queue):
                if waiting_queue is not None:
                    waiting_queue.notify()

        state = {"started": False, "cancelled": False}
        lock = threading.Lock()

        def invoke():
            with lock:
                if state["cancelled"]:
                    return None
                state["started"] = True
            try:
                if queue is not None:
                    # Linearize actual invocation admission against terminal
                    # drain. Never hold the queue lock while executing a tool.
                    with queue._lock:
                        if queue._closed:
                            raise ToolError(refusal_message)
                return fn(*args, **kwargs)
            finally:
                # The async waiter can disappear while a synchronous mutation
                # continues. Only real worker completion releases its occupancy.
                release()

        try:
            return await anyio.to_thread.run_sync(
                invoke, limiter=anyio.CapacityLimiter(1)
            )
        except BaseException:
            with lock:
                if not state["started"]:
                    state["cancelled"] = True
                    release()
            raise

    threaded.__signature__ = inspect.signature(fn, eval_str=True)
    return threaded
