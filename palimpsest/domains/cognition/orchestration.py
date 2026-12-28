"""Opt-in bounded coordinator for exact, authorized cognition evidence."""

from __future__ import annotations

import json
from time import monotonic

from .evidence_hierarchy import Limits, traverse

_PRODUCER_SEAL = object()


class _ProducerOutcome(dict):
    """JSON-compatible coordinator output with an in-process integrity seal."""

    def __init__(self, value, selections, seal):
        if seal is not _PRODUCER_SEAL:
            raise TypeError("producer-created outcome required")
        super().__init__(value)
        self._seal = seal
        self._selections_json = tuple(
            json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            for item in selections
        )
        self._content_json = json.dumps(self, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def producer_selections(outcome):
    """Return coordinator-bound selections only for an intact producer result."""
    if type(outcome) is not _ProducerOutcome or outcome._seal is not _PRODUCER_SEAL:
        return None
    try:
        current = json.dumps(outcome, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if current != outcome._content_json:
            return None
        return [json.loads(item) for item in outcome._selections_json]
    except (TypeError, ValueError):
        return None


def _produced(value, selections):
    return _ProducerOutcome(value, selections, _PRODUCER_SEAL)


def _budget_receipt(requested, limits, candidates_used, bytes_used):
    return {
        "candidates": min(requested, limits.candidates),
        "bytes": limits.bytes,
        "depth": limits.depth,
        "fanout": limits.fanout,
        "timeout_ms": limits.timeout_ms,
        "candidates_used": candidates_used,
        "bytes_used": bytes_used,
    }


def coordinate(source, routes, *, graph, scope, revisions, recheck, budget,
               limits=None, deadline=None, cancellation=None, opted_in=False,
               now=monotonic):
    """Fairly allocate one request budget across named evidence routes.

    Routes are polled round-robin with a one-item quota. A single deadline and
    cancellation signal cover selection, hierarchy traversal and final auth.
    Results contain citations only after all selected roots pass final auth.
    """
    empty = {"status": "unsupported", "evidence": [], "coverage": {}}
    if opted_in is not True:
        return empty
    if type(budget) is not int or budget < 1:
        raise ValueError("budget must be a positive integer")
    if limits is None:
        limits = Limits(candidates=budget)
    if type(limits) is not Limits:
        raise TypeError("Limits required")
    if deadline is None:
        deadline = now() + limits.timeout_ms / 1000
    if now() >= deadline or (cancellation is not None and cancellation.is_set()):
        return {"status": "unavailable", "evidence": [], "coverage": {}}
    if not isinstance(routes, (list, tuple)):
        raise ValueError("routes must be a list")
    if len(routes) > limits.fanout:
        raise ValueError("route count exceeds fanout limit")
    names = set()
    for route in routes:
        if (not isinstance(route, dict) or set(route) != {"name", "query"}
                or not isinstance(route["name"], str) or not route["name"]
                or not isinstance(route["query"], str) or not route["query"]
                or route["name"] in names):
            raise ValueError("routes require unique names and non-empty queries")
        names.add(route["name"])
    roots, coverage, selected = [], {}, []
    remaining = min(budget, limits.candidates)
    used_bytes = 0

    def finish(status, assembled):
        output = {"status": status, "evidence": assembled, "coverage": coverage,
                  "budget": _budget_receipt(budget, limits,
                                            min(budget, limits.candidates) - remaining,
                                            used_bytes)}
        # Include the encoded counter itself, even when there are no results.
        base_bytes = used_bytes
        while True:
            reported_bytes = base_bytes + len(json.dumps(
                output, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
            if output["budget"]["bytes_used"] == reported_bytes:
                break
            output["budget"]["bytes_used"] = reported_bytes
        if reported_bytes > limits.bytes:
            raise ValueError("request byte limit exceeded")
        return _produced(output, selected)

    try:
        for route_index, route in enumerate(routes):
            if remaining <= 0:
                coverage[route["name"]] = "unavailable"
                continue
            if now() >= deadline or (cancellation is not None and cancellation.is_set()):
                raise TimeoutError
            routes_left = len(routes) - route_index
            route_budget = min(32, remaining, (remaining + routes_left - 1) // routes_left)
            response = source.select(route["query"], {"max_ids": route_budget, "max_bytes": limits.bytes - used_bytes})
            if not isinstance(response, dict):
                raise RuntimeError("unavailable route response")
            try:
                used_bytes += len(json.dumps(response, sort_keys=True, separators=(",", ":"),
                                             ensure_ascii=False).encode("utf-8"))
            except (TypeError, ValueError) as exc:
                raise RuntimeError("invalid route response") from exc
            if used_bytes > limits.bytes:
                raise ValueError("request byte limit exceeded")
            refs = response.get("refs")
            truncation = response.get("truncation")
            if not isinstance(refs, list) or len(refs) > route_budget or truncation not in {"none", "confirmed", "unknown"}:
                raise RuntimeError("incomplete route response")
            if refs:
                selected.append(response)
            for ref in refs:
                if not isinstance(ref, dict):
                    raise RuntimeError("invalid route selection")
                ident, revision = ref.get("id"), ref.get("revision")
                if not isinstance(ident, str) or not ident or not isinstance(revision, str) or not revision:
                    raise RuntimeError("invalid route selection")
                if revisions.get(ident) != revision:
                    raise ValueError("stale route selection")
                if ident not in roots:
                    roots.append(ident)
            remaining -= len(refs)
            if truncation == "none":
                coverage[route["name"]] = "complete" if refs or not response.get("has_more", False) else "incomplete"
            else:
                coverage[route["name"]] = "incomplete"
            if not refs and truncation == "none":
                coverage[route["name"]] = "unsupported"
        omitted = any(value == "unavailable" for value in coverage.values())
        if not roots:
            status = "incomplete" if "incomplete" in coverage.values() or omitted else "unsupported"
            return finish(status, [])
        if now() >= deadline or (cancellation is not None and cancellation.is_set()):
            raise TimeoutError
        traversal_deadline = deadline - now()
        traversal_limits = Limits(depth=limits.depth, fanout=limits.fanout,
                                  bytes=max(1, limits.bytes - used_bytes),
                                  candidates=min(limits.candidates, budget),
                                  timeout_ms=max(1, int(traversal_deadline * 1000)))
        traversal = traverse(graph, roots, scope=scope, limits=traversal_limits,
                             now=now, revisions=revisions)
        used_bytes += len(json.dumps(traversal, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8"))
        if used_bytes > limits.bytes:
            raise ValueError("request byte limit exceeded")
        if traversal["partial"]:
            for name in coverage:
                if coverage[name] == "complete":
                    coverage[name] = "incomplete"
        for selection in selected:
            if now() >= deadline or (cancellation is not None and cancellation.is_set()):
                raise TimeoutError
            if hasattr(source, "revalidate"):
                status = source.revalidate(selection)
            else:
                from palimpsest.cognition import revalidate_selection
                status = revalidate_selection(source, selection)
            if not isinstance(status, dict) or status.get("status") != "ok":
                raise PermissionError("final authorization failed")
            if now() >= deadline or (cancellation is not None and cancellation.is_set()):
                raise TimeoutError
        assembled = []
        seen = set()
        for row in traversal["evidence"]:
            if now() >= deadline or (cancellation is not None and cancellation.is_set()):
                raise TimeoutError
            exact = (row["id"], row["revision"])
            if exact not in seen and recheck(row) == row["revision"]:
                assembled.append(row)
                seen.add(exact)
            else:
                raise ValueError("stale evidence source")
        if now() >= deadline or (cancellation is not None and cancellation.is_set()):
            raise TimeoutError
        status = "incomplete" if traversal["partial"] or omitted or "incomplete" in coverage.values() else "complete"
        return finish(status, assembled)
    except (TimeoutError, PermissionError, RuntimeError, ValueError, OSError):
        return {"status": "unavailable", "evidence": [],
                "coverage": {name: "unavailable" for name in names}}