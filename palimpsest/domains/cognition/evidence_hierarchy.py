"""Bounded, opt-in evidence traversal and multi-set assembly helpers."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from time import monotonic


@dataclass(frozen=True)
class Limits:
    depth: int = 4
    fanout: int = 8
    bytes: int = 65536
    candidates: int = 128
    timeout_ms: int = 250

    def __post_init__(self):
        for name in ("depth", "fanout", "bytes", "candidates", "timeout_ms"):
            value = getattr(self, name)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")


def _identity(ident, node, scope):
    if not isinstance(ident, str) or not ident or node.get("id", ident) != ident:
        raise ValueError("invalid exact evidence identity")
    if node.get("scope") != scope:
        raise PermissionError("cross-scope evidence join")
    revision = node.get("revision")
    if not isinstance(revision, (str, int)) or isinstance(revision, bool):
        raise ValueError("invalid exact evidence revision")
    return scope, ident, revision


def _check_deadline(now, deadline):
    if now() >= deadline:
        raise TimeoutError("evidence assembly deadline exceeded")


def _encode(value):
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("evidence is not serializable") from exc


def traverse(graph: Mapping, roots, *, scope, limits=None, now=monotonic, revisions=None):
    """Traverse a trusted in-memory graph under shared node, byte and time caps."""
    limits = Limits() if limits is None else limits
    deadline = now() + limits.timeout_ms / 1000
    roots = list(roots)
    used_bytes = len(_encode(roots))
    if used_bytes > limits.bytes:
        raise ValueError("evidence byte limit exceeded")
    active, complete, scanned_bytes = set(), set(), 0

    def reject_cycles(ident):
        nonlocal scanned_bytes
        _check_deadline(now, deadline)
        if ident in active:
            raise ValueError("cycle in evidence hierarchy")
        if ident in complete:
            return
        if len(complete) + len(active) >= limits.candidates:
            raise ValueError("evidence candidate limit exceeded")
        node = graph.get(ident)
        if not isinstance(node, Mapping):
            raise ValueError("missing hierarchy dependency")
        _identity(ident, node, scope)
        active.add(ident)
        edges = node.get("children", []) + node.get("dependencies", [])
        if not isinstance(edges, (list, tuple)) or len(edges) > limits.fanout * 2:
            raise ValueError("invalid or over-limit evidence dependencies")
        scanned_bytes += len(_encode(node))
        if scanned_bytes + used_bytes > limits.bytes:
            raise ValueError("evidence byte limit exceeded")
        for child in edges:
            reject_cycles(child)
        active.remove(ident)
        complete.add(ident)

    for root in roots:
        reject_cycles(root)
    queue = [(root, 0, ()) for root in roots]
    visited, citations, evidence = set(), set(), []
    partial = False
    while queue:
        _check_deadline(now, deadline)
        ident, depth, ancestors = queue.pop(0)
        if ident in ancestors:
            raise ValueError("cycle in evidence hierarchy")
        if ident in visited:
            continue
        if len(visited) >= limits.candidates:
            partial = True
            break
        node = graph.get(ident)
        if not isinstance(node, Mapping):
            raise ValueError("missing hierarchy dependency")
        exact = _identity(ident, node, scope)
        if exact in visited:
            continue
        if revisions is not None and revisions.get(ident) != node["revision"]:
            raise ValueError("stale evidence dependency")
        dependencies = node.get("dependencies", [])
        if not isinstance(dependencies, (list, tuple)) or len(dependencies) > limits.fanout:
            raise ValueError("invalid or over-limit evidence dependencies")
        for dependency in dependencies:
            dep_node = graph.get(dependency)
            if not isinstance(dep_node, Mapping):
                raise ValueError("missing hierarchy dependency")
            _identity(dependency, dep_node, scope)
            if revisions is None or dependency not in revisions or revisions[dependency] != dep_node["revision"]:
                raise ValueError("stale evidence dependency")
            if dependency == ident or dependency in ancestors:
                raise ValueError("cycle in evidence hierarchy")
        children = node.get("children", [])
        if not isinstance(children, (list, tuple)):
            raise ValueError("invalid evidence children")
        if len(children) > limits.fanout:
            partial = True
            children = children[:limits.fanout]
        used_bytes += len(_encode(node))
        if used_bytes > limits.bytes:
            raise ValueError("evidence byte limit exceeded")
        visited.add(exact)
        citation = node.get("citation")
        citation_key = (scope, ident, node["revision"])
        if citation is not None and citation_key not in citations:
            evidence.append({"id": ident, "scope": scope, "revision": node["revision"], "citation": citation})
            citations.add(citation_key)
        if depth < limits.depth:
            queue.extend((child, depth + 1, ancestors + (ident,)) for child in children)
        elif children:
            partial = True
    result = {"evidence": evidence, "partial": partial, "candidates": len(visited)}
    if len(_encode(result)) > limits.bytes:
        raise ValueError("evidence byte limit exceeded")
    _check_deadline(now, deadline)
    return result


def assemble(sets, *, scope, recheck: Callable, limits=None, now=monotonic):
    """Recheck each transitive source before allowlisted assembly; stores are not atomic."""
    limits = Limits() if limits is None else limits
    deadline = now() + limits.timeout_ms / 1000
    if not isinstance(sets, Mapping):
        raise ValueError("sets must be a mapping")
    used_bytes = len(_encode(sets))
    if used_bytes > limits.bytes:
        raise ValueError("evidence byte limit exceeded")
    evidence, seen, verified, coverage = [], set(), set(), {}
    candidates = 0

    def verify(item, ancestors=()):
        nonlocal candidates, used_bytes
        _check_deadline(now, deadline)
        if not isinstance(item, Mapping):
            raise ValueError("invalid evidence item")
        exact = _identity(item.get("id"), item, scope)
        if exact in ancestors:
            raise ValueError("cycle in evidence dependencies")
        if exact in verified:
            return exact
        candidates += 1
        if candidates > limits.candidates:
            raise ValueError("evidence candidate limit exceeded")
        current = recheck(dict(item))
        if current != exact[2]:
            raise ValueError("stale or unchecked evidence source")
        used_bytes += len(_encode(item))
        if used_bytes > limits.bytes:
            raise ValueError("evidence byte limit exceeded")
        dependencies = item.get("dependencies", [])
        if not isinstance(dependencies, (list, tuple)) or len(dependencies) > limits.fanout:
            raise ValueError("invalid or over-limit evidence dependencies")
        next_ancestors = ancestors + (exact,)
        for dependency in dependencies:
            verify(dependency, next_ancestors)
        citation = item.get("citation")
        if not isinstance(citation, str) or not citation:
            raise ValueError("missing evidence citation")
        row = {"id": exact[1], "scope": scope, "revision": exact[2], "citation": citation}
        if "content" in item:
            content = item["content"]
            if not isinstance(content, str):
                raise ValueError("invalid evidence content")
            row["content"] = content
        if "content_sha256" in item:
            row["content_sha256"] = item["content_sha256"]
        if exact not in seen:
            evidence.append(row)
            seen.add(exact)
        verified.add(exact)
        return exact

    for name, items in sets.items():
        _check_deadline(now, deadline)
        if not isinstance(name, str) or not isinstance(items, (list, tuple)):
            raise ValueError("invalid evidence set")
        coverage[name] = "complete"
        if len(items) > limits.fanout:
            coverage[name] = "partial"
            items = items[:limits.fanout]
        for item in items:
            _check_deadline(now, deadline)
            if candidates >= limits.candidates:
                coverage[name] = "partial"
                break
            exact = verify(item)
            if exact in seen:
                continue
            citation = item.get("citation")
            if not isinstance(citation, str) or not citation:
                raise ValueError("missing evidence citation")
            row = {"id": exact[1], "scope": scope, "revision": exact[2], "citation": citation}
            if "content" in item:
                content = item["content"]
                if not isinstance(content, str):
                    raise ValueError("invalid evidence content")
                row["content"] = content
            if "content_sha256" in item:
                row["content_sha256"] = item["content_sha256"]
            evidence.append(row)
            seen.add(exact)
    result = {"evidence": evidence, "coverage": coverage, "atomic": False}
    if len(_encode(result)) > limits.bytes:
        raise ValueError("evidence byte limit exceeded")
    _check_deadline(now, deadline)
    return result
