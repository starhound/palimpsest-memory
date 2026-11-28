"""Response-local lifecycle evidence; never a node stream or durable ledger."""

from contextlib import contextmanager
from contextvars import ContextVar

_OPERATIONS = frozenset({"remember", "correct", "forget", "retention_execute"})
_current = ContextVar("palimpsest_lifecycle_activity", default=None)


@contextmanager
def capture(enabled=True):
    """Capture one dispatch in this context; never retain arguments or results."""
    state = {} if enabled else None
    token = _current.set(state)
    try:
        yield state
    finally:
        _current.reset(token)


def active():
    return _current.get() is not None


def accepted(operation):
    try:
        state = _current.get()
        if state is not None and operation in _OPERATIONS:
            state.update(operation=operation, commit_status="not_observed")
    except Exception:
        pass  # Optional evidence cannot replace the business result/refusal.


def committed(observation, replayed):
    try:
        state = _current.get()
        if state is not None and "operation" in state:
            state["commit_status"] = (
                "pending_outer_transaction"
                if observation["nested"]
                else "replayed"
                if replayed
                else "committed_new"
            )
    except Exception:
        pass


def receipt(state, outcome):
    try:
        if not state or state.get("operation") not in _OPERATIONS:
            return None
        status = state["commit_status"]
        if status not in {
            "not_observed",
            "pending_outer_transaction",
            "replayed",
            "committed_new",
        }:
            return None
        if outcome not in {"returned", "failed"}:
            return None
        return {
            "version": "lifecycle-activity-v1",
            "operation": state["operation"],
            "request_accepted": True,
            "outcome": outcome,
            "commit_status": status,
            "mutation_committed": status == "committed_new",
            "node_events": False,
            "retrieval_path": False,
            "stream": False,
        }
    except Exception:
        return None


def attach(payload, state, outcome):
    """A failed optional formatter must not invite a committed-write retry."""
    try:
        activity = receipt(state, outcome)
        if activity is not None:
            payload["activity"] = activity
    except Exception:
        pass
    return payload
