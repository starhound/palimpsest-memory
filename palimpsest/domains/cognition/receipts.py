"""Content-free, read-only receipts for already-produced cognition results."""

from __future__ import annotations

import math
from collections.abc import Mapping

from palimpsest.cognition import revalidate_selection

_UNAVAILABLE = {
    "status": "unavailable", "routes": None, "evidence": None,
    "budget": None, "refresh": None, "consolidation": None,
}
_ROUTE_NAMES = frozenset({
    "history", "episode", "current", "incident", "correction", "authority",
    "dense", "lexical", "entity", "bsc", "hierarchy", "temporal",
})
_STATUSES = frozenset({"complete", "incomplete", "unsupported", "unavailable"})
_RECEIPT_STATUSES = frozenset({
    "complete", "incomplete", "unsupported", "unavailable", "refreshed",
    "not_needed", "skipped", "bound", "created", "reused",
})


def _count(value):
    return type(value) is int and value >= 0


def _safe_budget(value):
    if not isinstance(value, Mapping):
        return None
    result = {key: value[key] for key in (
        "candidates", "bytes", "depth", "fanout", "timeout_ms",
        "candidates_used", "bytes_used",
    ) if key in value and _count(value[key])}
    return result or None


def _safe_receipt(value, current):
    if value is None:
        return None
    if (not isinstance(value, Mapping) or not isinstance(value.get("status"), str)
            or value["status"] not in _RECEIPT_STATUSES):
        raise ValueError("invalid ancillary receipt")
    result = {"status": value["status"]}
    generation = value.get("generation")
    if generation is not None:
        if not _count(generation):
            raise ValueError("invalid receipt generation")
        result["generation"] = generation
    refs = value.get("refs")
    if refs is not None:
        if not isinstance(refs, list):
            raise ValueError("invalid receipt refs")
        result["refs"] = []
        for ref in refs:
            if not isinstance(ref, Mapping):
                raise ValueError("invalid receipt ref")
            ident, revision = ref.get("id"), ref.get("revision")
            if (not isinstance(ident, str) or not isinstance(revision, str)
                    or current.get(ident) != revision):
                raise ValueError("receipt ref is not current and authorized")
            result["refs"].append({"id": ident, "revision": revision})
    return result


def selection_receipt(source, selection, outcome, *, authorized=True, budget=None,
                      refresh=None, consolidation=None):
    """Project a producer result after exact current reauthorization.

    Revalidates the exact selection and snapshots every citation, including
    transitive evidence. It does not select, refresh, reconcile, adjudicate, or
    materialize data.
    """
    if authorized is not True:
        return dict(_UNAVAILABLE)
    try:
        from palimpsest.domains.cognition.orchestration import producer_selections
        bound_selections = producer_selections(outcome)
        if bound_selections is None or not any(item == selection for item in bound_selections):
            return dict(_UNAVAILABLE)
        for bound in bound_selections:
            state = revalidate_selection(source, bound)
            if not isinstance(state, Mapping) or state.get("status") != "ok":
                return dict(_UNAVAILABLE)
        if (not isinstance(selection, Mapping) or not isinstance(selection.get("refs"), list)
                or not isinstance(outcome, Mapping) or outcome.get("status") not in _STATUSES
                or not isinstance(outcome.get("coverage"), Mapping)
                or not isinstance(outcome.get("evidence"), list)):
            return dict(_UNAVAILABLE)
        ids = []
        for ref in selection["refs"]:
            if not isinstance(ref, Mapping) or not isinstance(ref.get("id"), str):
                return dict(_UNAVAILABLE)
            ids.append(ref["id"])
        evidence = outcome["evidence"]
        for row in evidence:
            if (not isinstance(row, Mapping) or not isinstance(row.get("id"), str)
                    or not isinstance(row.get("revision"), str)):
                return dict(_UNAVAILABLE)
            ids.append(row["id"])
        authorized_ids = set(ids)
        for receipt in (refresh, consolidation):
            if receipt is not None:
                if not isinstance(receipt, Mapping):
                    return dict(_UNAVAILABLE)
                refs = receipt.get("refs", [])
                if not isinstance(refs, list):
                    return dict(_UNAVAILABLE)
                for ref in refs:
                    if (not isinstance(ref, Mapping) or not isinstance(ref.get("id"), str)
                            or ref["id"] not in authorized_ids):
                        return dict(_UNAVAILABLE)
                    ids.append(ref["id"])
        ids = list(dict.fromkeys(ids))
        _, rows = source.snapshot(ids, partial=True)
        current = {row["id"]: row["revision"] for row in rows}
        if len(current) != len(ids):
            return dict(_UNAVAILABLE)
        citations = []
        for row in evidence:
            ident, revision = row["id"], row["revision"]
            if not ident or not revision or current.get(ident) != revision:
                return dict(_UNAVAILABLE)
            citation = {"id": ident, "revision": revision}
            route = row.get("route")
            if route is not None:
                if not isinstance(route, str) or route not in _ROUTE_NAMES:
                    return dict(_UNAVAILABLE)
                citation["route"] = route
            score = row.get("score")
            if score is not None:
                if type(score) not in (int, float) or not math.isfinite(score):
                    return dict(_UNAVAILABLE)
                citation["score"] = score
            citations.append(citation)
        routes = {}
        for name, status in outcome["coverage"].items():
            if not isinstance(name, str) or not isinstance(status, str) or status not in _STATUSES:
                return dict(_UNAVAILABLE)
            if name in _ROUTE_NAMES:
                routes[name] = status
        return {
            "status": outcome["status"], "routes": routes, "evidence": citations,
            "budget": _safe_budget(outcome.get("budget")),
            "refresh": _safe_receipt(refresh, current),
            "consolidation": _safe_receipt(consolidation, current),
        }
    except Exception:
        return dict(_UNAVAILABLE)
