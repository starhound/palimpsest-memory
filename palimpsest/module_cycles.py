"""Bounded SCC summaries for indexed static module-import edges."""

from itertools import islice

VERSION = "module-import-scc-v1"
MAX_MODULE_NODES = 1024
MAX_MODULE_EDGES = 2048
MAX_REPORTED_COMPONENTS = 32
MAX_REPORTED_MEMBERS = 16


def load_module_cycle_summary(value):
    """Validate the bounded persisted summary before exposing indexed paths."""
    if (not isinstance(value, dict) or value.get("version") != VERSION
            or value.get("status") not in {"complete", "incomplete"}
            or value.get("basis") != "resolved_static_module_import_edges"
            or value.get("claims_execution_cycles") is not False
            or value.get("full_graph_claimed") is not False
            or type(value.get("truncated")) is not bool
            or type(value.get("cycle_count_exact")) is not bool):
        return _incomplete("receipt_invalid")
    cycles = value.get("cycles")
    count = value.get("observed_cycle_count")
    if (not isinstance(cycles, list) or len(cycles) > MAX_REPORTED_COMPONENTS
            or (count is not None and (type(count) is not int or count < 0))):
        return _incomplete("receipt_invalid")
    for component in cycles:
        members = component.get("members") if isinstance(component, dict) else None
        member_count = component.get("member_count") if isinstance(component, dict) else None
        if (not isinstance(members, list) or len(members) > MAX_REPORTED_MEMBERS
                or type(member_count) is not int or member_count < len(members)
                or type(component.get("members_truncated")) is not bool):
            return _incomplete("receipt_invalid")
        for member in members:
            path = member.get("file_path") if isinstance(member, dict) else None
            name = member.get("module") if isinstance(member, dict) else None
            if (not isinstance(path, str) or not path or path.startswith("/")
                    or "\\" in path or ".." in path.split("/")
                    or not isinstance(name, str) or not name or len(name) > 512):
                return _incomplete("receipt_invalid")
    reason = value.get("reason")
    if reason is not None and (not isinstance(reason, str) or len(reason) > 64):
        return _incomplete("receipt_invalid")
    return value


def summarize_module_cycles(edges, *, complete=True, reason=None):
    """Summarize observed cycles without implying runtime execution cycles."""
    bounded_edges = list(islice(edges, MAX_MODULE_EDGES + 1))
    if len(bounded_edges) > MAX_MODULE_EDGES:
        return _incomplete("edge_limit")

    normalized = sorted({
        (edge["source_path"], edge["source_name"], edge["target_path"], edge["target_name"])
        for edge in bounded_edges
    })
    nodes = sorted({(edge[0], edge[1]) for edge in normalized}
                   | {(edge[2], edge[3]) for edge in normalized})
    if len(nodes) > MAX_MODULE_NODES:
        return _incomplete("node_limit")

    adjacency = {node: [] for node in nodes}
    reverse = {node: [] for node in nodes}
    for source_path, source_name, target_path, target_name in normalized:
        source = (source_path, source_name)
        target = (target_path, target_name)
        adjacency[source].append(target)
        reverse[target].append(source)
    for neighbors in adjacency.values():
        neighbors.sort()
    for neighbors in reverse.values():
        neighbors.sort()

    visited = set()
    finish_order = []
    for root in nodes:
        if root in visited:
            continue
        visited.add(root)
        stack = [(root, 0)]
        while stack:
            node, child_index = stack[-1]
            neighbors = adjacency[node]
            if child_index < len(neighbors):
                target = neighbors[child_index]
                stack[-1] = (node, child_index + 1)
                if target not in visited:
                    visited.add(target)
                    stack.append((target, 0))
            else:
                finish_order.append(node)
                stack.pop()

    assigned = set()
    components = []
    for root in reversed(finish_order):
        if root in assigned:
            continue
        assigned.add(root)
        component = []
        stack = [root]
        while stack:
            node = stack.pop()
            component.append(node)
            for source in reversed(reverse[node]):
                if source not in assigned:
                    assigned.add(source)
                    stack.append(source)
        if len(component) > 1 or root in adjacency[root]:
            components.append(sorted(component))
    components.sort(key=lambda component: component[0])

    reported = []
    for component in components[:MAX_REPORTED_COMPONENTS]:
        reported.append({
            "members": [
                {"file_path": path, "module": name}
                for path, name in component[:MAX_REPORTED_MEMBERS]
            ],
            "member_count": len(component),
            "members_truncated": len(component) > MAX_REPORTED_MEMBERS,
        })
    truncated = len(components) > MAX_REPORTED_COMPONENTS
    exact = complete and not truncated
    return {
        "version": VERSION,
        "status": "complete" if exact else "incomplete",
        "reason": None if exact else reason or ("component_output_limit" if truncated else "source_graph_incomplete"),
        "basis": "resolved_static_module_import_edges",
        "cycles": reported,
        "observed_cycle_count": len(components),
        "cycle_count_exact": exact,
        "truncated": truncated,
        "claims_execution_cycles": False,
        "full_graph_claimed": False,
    }


def _incomplete(reason):
    return {
        "version": VERSION,
        "status": "incomplete",
        "reason": reason,
        "basis": "resolved_static_module_import_edges",
        "cycles": [],
        "observed_cycle_count": None,
        "cycle_count_exact": False,
        "truncated": True,
        "claims_execution_cycles": False,
        "full_graph_claimed": False,
    }
