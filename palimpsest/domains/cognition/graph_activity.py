"""Process-local HTTP pull leases for graph selections and opt-in corrections."""

import hashlib
import json
import threading
import time
import uuid

from contracts.operations import validate

from palimpsest import lifecycle_activity
from palimpsest.domains.storage.security import AuthenticationError, CredentialRegistry


def _fingerprint(args):
    args = dict(args)
    args.pop("include_activity", None)
    return hashlib.sha256(json.dumps(args, sort_keys=True).encode()).hexdigest()


class GraphActivitySubscriptions:
    """No query, content or bearer retention; one credential owns each lease.

    HTTP transport sessions only, deliberately not canonical memory operations.
    Poll consumes at most sixteen receipts; connection loss can lose that batch.
    """

    def __init__(self, service):
        self.service = service
        self._lock = threading.RLock()
        self._subscriptions = {}

    def _prune(self):
        now = time.monotonic()
        for ident, sub in list(self._subscriptions.items()):
            if now >= sub["expires"]:
                del self._subscriptions[ident]
                continue
            retained = [
                item
                for item in sub["events"]
                if now < item[1] and time.time() < item[0]["expires_at"]
            ]
            dropped = len(sub["events"]) - len(retained)
            if dropped:
                sub["dropped"] += dropped
                sub["reasons"].add("expired")
                sub["events"] = retained

    @property
    def buffered_events(self):
        with self._lock:
            self._prune()
            return sum(len(s["events"]) for s in self._subscriptions.values())

    @property
    def subscription_count(self):
        with self._lock:
            self._prune()
            return len(self._subscriptions)

    def invalidate_token(self, token):
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self._lock:
            for ident, sub in list(self._subscriptions.items()):
                if sub["token_hash"] == digest:
                    del self._subscriptions[ident]

    def _authenticate(self, token):
        try:
            return self.service.security.authenticate(token)
        except Exception:
            self.invalidate_token(token)
            raise

    def execute(self, body, principal, token):
        CredentialRegistry.require(principal, "agent", self.service.store.workspace)
        if not isinstance(body, dict):
            raise ValueError("invalid graph subscription request")
        action = body.get("action")
        fields = {
            "open": {"action", "graph_args"},
            "poll": {"action", "subscription_id", "graph_args"},
            "close": {"action", "subscription_id", "graph_args"},
            "logout": {"action"},
        }
        if (
            not isinstance(action, str)
            or action not in fields
            or set(body)
            - (
                {"include_mutations", "include_evidence", "include_requests"}
                if action == "open"
                else set()
            )
            != fields[action]
        ):
            raise ValueError("invalid graph subscription request")
        if action == "open":
            for mode in ("include_mutations", "include_evidence", "include_requests"):
                if type(body.get(mode, False)) is not bool:
                    raise ValueError("invalid graph subscription mode")
        current = self._authenticate(token)
        if current != principal:
            self.invalidate_token(token)
            raise AuthenticationError("unauthorized")
        if action == "logout":
            self.invalidate_token(token)
            return {"closed": True}
        graph_args = body["graph_args"]
        validate("brain_map", graph_args)
        if "include_activity" in graph_args:
            raise ValueError("graph_args must omit include_activity")
        if body.get("include_evidence") and set(graph_args) != {"query"}:
            raise ValueError("evidence leases require query-only graph_args")
        fingerprint = _fingerprint(graph_args)
        ident = body.get("subscription_id")
        with self._lock:
            self._prune()
            if action == "open":
                if (
                    len(self._subscriptions) >= 64
                    or sum(
                        s["principal"].credential_id == principal.credential_id
                        for s in self._subscriptions.values()
                    )
                    >= 4
                ):
                    raise ValueError("graph subscription capacity reached")
                ident = uuid.uuid4().hex
                self._subscriptions[ident] = {
                    "principal": principal,
                    "token_hash": hashlib.sha256(token.encode()).hexdigest(),
                    "fingerprint": fingerprint,
                    "events": [],
                    "expires": time.monotonic() + 60,
                    "dropped": 0,
                    "reasons": set(),
                    "ready": False,
                    "include_mutations": body.get("include_mutations", False),
                    "include_evidence": body.get("include_evidence", False),
                    "include_requests": body.get("include_requests", False),
                }
            else:
                if not isinstance(ident, str) or len(ident) != 32:
                    raise ValueError("invalid subscription identifier")
                sub = self._subscriptions.get(ident)
                if sub is None or sub["principal"] != principal:
                    raise KeyError("graph subscription not found")
                if sub["fingerprint"] != fingerprint:
                    raise ValueError("graph subscription query mismatch")
                if action == "close":
                    del self._subscriptions[ident]
                    return {"closed": True}
            include_evidence = self._subscriptions[ident]["include_evidence"]
        # Recompute current authorization/lifecycle admission; never retain query text.
        try:
            graph = self.service.dispatch("brain_map", graph_args, principal=principal)
            evidence = []
            if include_evidence and action == "poll":
                selected = self.service.dispatch(
                    "search", graph_args, principal=principal
                )
                evidence = self._evidence_edges(selected)
            current = self._authenticate(token)
            if current != principal:
                self.invalidate_token(token)
                raise AuthenticationError("unauthorized")
        except Exception:
            if action == "open":
                with self._lock:
                    self._subscriptions.pop(ident, None)
            raise
        with self._lock:
            self._prune()
            sub = self._subscriptions.get(ident)
            if sub is None or sub["principal"] != principal:
                raise KeyError("graph subscription not found")
            if action == "open":
                # Logout/revocation may have cancelled the reserved opening lease.
                sub["ready"] = True
                return {
                    "subscription_id": ident,
                    "lease_seconds": 60,
                    "transport": "http_pull",
                }
            visible = {node["id"] for node in graph["nodes"]}
            graph_edges = {
                (edge["source"], edge["target"], edge["relation"], edge["basis"])
                for edge in graph["edges"]
            }
            current_evidence = {json.dumps(edge, sort_keys=True) for edge in evidence}
            events = [
                event
                for event, _ in sub["events"]
                if set(event["node_ids"]) <= visible
                and all(
                    json.dumps(edge, sort_keys=True) in current_evidence
                    and (
                        edge["source"],
                        edge["target"],
                        edge["relation"],
                        edge["basis"],
                    )
                    in graph_edges
                    for edge in event.get("edges", [])
                )
            ]
            dropped = len(sub["events"]) - len(events)
            if dropped:
                sub["dropped"] += dropped
                sub["reasons"].add("visibility_changed")
            sub["events"] = []
            result = {
                "version": "graph-subscription-v1",
                "events": events,
                "mutation_events": sub["include_mutations"],
                "retrieval_paths": False,
                "replay_supported": False,
                "gap": bool(sub["dropped"]),
                "dropped_events": sub["dropped"],
                "gap_reasons": sorted(sub["reasons"]),
                "history_complete": False,
                "delivery_semantics": "consume_before_send",
            }
            if sub["include_evidence"]:
                result["evidence_paths"] = True
                result["evidence_operations"] = ["search"]
                result["evidence_semantics"] = "returned_citation_not_traversal"
            if sub["include_mutations"]:
                result["mutation_operations"] = ["correct"]
            if sub["include_requests"]:
                result["request_events"] = True
                result["request_operations"] = ["correct", "forget"]
            sub["dropped"] = 0
            sub["reasons"].clear()
            return result

    def publish(self, principal, args, graph):
        fingerprint = _fingerprint(args)
        events = graph.get("activity", {}).get("events", [])
        if not events:
            return
        with self._lock:
            self._prune()
            for sub in self._subscriptions.values():
                if (
                    sub["ready"]
                    and sub["principal"] == principal
                    and sub["fingerprint"] == fingerprint
                ):
                    for event in events:
                        self._append(sub, event)

    @staticmethod
    def _append(sub, event):
        sub["events"].append((json.loads(json.dumps(event)), time.monotonic() + 10))
        while (
            len(sub["events"]) > 16
            or sum(len(json.dumps(e).encode()) for e, _ in sub["events"]) > 32768
        ):
            sub["events"].pop(0)
            sub["dropped"] += 1
            sub["reasons"].add("buffer_overflow")

    def publish_request(self, principal, state, args, outcome):
        """Observe validated admission after dispatch, not execution or commit.

        Target IDs remain provisional until current same-query graph admission.
        Replay is a new request attempt, never another committed-mutation event.
        """
        receipt = lifecycle_activity.receipt(state, outcome)
        if (
            receipt is None
            or receipt["operation"] not in {"correct", "forget"}
            or not isinstance(args, dict)
            or not isinstance(args.get("id"), str)
            or not 0 < len(args["id"]) <= 256
        ):
            return
        with self._lock:
            self._prune()
            if not any(
                sub["ready"]
                and sub["include_requests"]
                and sub["principal"] == principal
                for sub in self._subscriptions.values()
            ):
                return
        raw = json.dumps(
            [
                self.service.store.namespace,
                self.service.store.workspace,
                "memory",
                args["id"],
            ],
            separators=(",", ":"),
        ).encode()
        now = time.time()
        event = {
            "id": uuid.uuid4().hex,
            "operation_class": receipt["operation"],
            "phase": "request_accepted",
            "outcome": receipt["outcome"],
            "commit_observation": receipt["commit_status"],
            "observed_after_dispatch": True,
            "occurred_at": now,
            "expires_at": now + 10,
            "node_ids": ["memory:" + hashlib.sha256(raw).hexdigest()],
            "mutation_committed": False,
            "retrieval_path": False,
        }
        with self._lock:
            self._prune()
            for sub in self._subscriptions.values():
                if (
                    sub["ready"]
                    and sub["include_requests"]
                    and sub["principal"] == principal
                ):
                    self._append(sub, event)

    def publish_mutation(self, principal, state, result):
        """Retain a provisional successor ID; poll requires current graph admission.

        Only this listener's new authoritative correction commits qualify.
        No query/content/raw ID is retained, and no prior-node traversal is implied.
        """
        if (
            not state
            or state.get("operation") != "correct"
            or state.get("commit_status") != "committed_new"
            or not isinstance(result, dict)
            or not isinstance(result.get("id"), str)
            or not 0 < len(result["id"]) <= 256
        ):
            return
        # Match the brain-map's scope-bound memory node identity, not a raw ID.
        raw = json.dumps(
            [
                self.service.store.namespace,
                self.service.store.workspace,
                "memory",
                result["id"],
            ],
            separators=(",", ":"),
        ).encode()
        now = time.time()
        event = {
            "id": uuid.uuid4().hex,
            "operation_class": "correct",
            "phase": "committed_new",
            "occurred_at": now,
            "expires_at": now + 10,
            "node_ids": ["memory:" + hashlib.sha256(raw).hexdigest()],
            "mutation_committed": True,
            "retrieval_path": False,
        }
        with self._lock:
            self._prune()
            for sub in self._subscriptions.values():
                if (
                    sub["ready"]
                    and sub["include_mutations"]
                    and sub["principal"] == principal
                ):
                    self._append(sub, event)

    def _evidence_edges(self, result):
        """Bind only actual bounded default-search selections to their citations.

        The digest is a change detector, not source authenticity or entailment.
        No result content or raw IDs survive in the retained receipt.
        """
        if not isinstance(result, dict) or not isinstance(result.get("results"), list):
            return []
        edges = []
        store = self.service.store
        for row in result["results"][:20]:
            citation = row.get("citation")
            ident = row.get("id")
            if (
                not isinstance(ident, str)
                or not 0 < len(ident) <= 256
                or not isinstance(row.get("content"), str)
                or row.get("namespace") != store.namespace
                or row.get("workspace") != store.workspace
                or not isinstance(citation, dict)
                or citation.get("version") != "citation-v1"
                or citation.get("fact_id") != ident
                or citation.get("revision_id") != ident
            ):
                continue
            nodes = []
            for kind in ("memory", "citation"):
                raw = json.dumps(
                    [store.namespace, store.workspace, kind, ident],
                    separators=(",", ":"),
                ).encode()
                nodes.append(kind + ":" + hashlib.sha256(raw).hexdigest())
            binding = [
                ident,
                row["content"],
                row.get("provenance_status"),
                row.get("provenance_hash"),
                row.get("provenance_version"),
                citation,
            ]
            edges.append(
                {
                    "source": nodes[0],
                    "target": nodes[1],
                    "relation": "provenance",
                    "basis": "recorded",
                    "evidence_binding": hashlib.sha256(
                        json.dumps(binding, sort_keys=True).encode()
                    ).hexdigest(),
                }
            )
        return edges

    def publish_search(self, principal, args, result):
        """Observe returned citation edges, not inferred internal search traversal.

        Only the default, query-only search contract participates in v1. No
        policies, temporal modes, alternate transports or BSC activity are implied.
        """
        if not isinstance(args, dict) or set(args) != {"query"}:
            return
        fingerprint = _fingerprint(args)
        with self._lock:
            self._prune()
            if not any(
                sub["ready"]
                and sub["include_evidence"]
                and sub["principal"] == principal
                and sub["fingerprint"] == fingerprint
                for sub in self._subscriptions.values()
            ):
                return
        edges = self._evidence_edges(result)
        if not edges:
            return
        now = time.time()
        events = [
            {
                "id": uuid.uuid4().hex,
                "operation_class": "search",
                "phase": "returned_evidence",
                "path_kind": "returned_citation_not_traversal",
                "occurred_at": now,
                "expires_at": now + 10,
                "node_ids": [edge["source"], edge["target"]],
                "edges": [edge],
                "mutation_committed": False,
                "retrieval_path": False,
            }
            for edge in edges
        ]
        with self._lock:
            self._prune()
            for sub in self._subscriptions.values():
                if (
                    sub["ready"]
                    and sub["include_evidence"]
                    and sub["principal"] == principal
                    and sub["fingerprint"] == fingerprint
                ):
                    for event in events:
                        self._append(sub, event)
