"""Opt-in bounded cross-process receipts and credential-owned collection leases.

A private derived sidecar contains hashes, operation classes and expiry only.
It is not evidence authority, an audit replacement, complete history or replay.
"""

import hashlib
import json
import os
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from palimpsest.domains.storage.security import CredentialRegistry

READS = frozenset({"search", "search_hybrid", "embedding_search", "search_page"})


def enabled():
    return os.environ.get("PALIMPSEST_ACTIVITY_STREAM") == "1"


def node_id(store, kind, ident, workspace=None):
    raw = json.dumps(
        [store.namespace, workspace or store.workspace, kind, ident],
        separators=(",", ":"),
    ).encode()
    return kind + ":" + hashlib.sha256(raw).hexdigest()


class Journal:
    def __init__(self, store):
        root = Path(str(store._path) + ".activity")
        root.mkdir(mode=0o700, exist_ok=True)
        st = root.lstat()
        if (
            not stat.S_ISDIR(st.st_mode)
            or st.st_uid != os.getuid()
            or (stat.S_IMODE(st.st_mode) & ~stat.S_ISGID) != 0o700
        ):
            raise ValueError("unsafe activity directory")
        self.path = root / "events.sqlite3"
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            st = os.fstat(fd)
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1
                or st.st_uid != os.getuid()
                or stat.S_IMODE(st.st_mode) != 0o600
            ):
                raise ValueError("unsafe activity journal")
        finally:
            os.close(fd)
        self.scope = hashlib.sha256(
            json.dumps([store.namespace, store.workspace]).encode()
        ).hexdigest()
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, expires REAL NOT NULL, payload TEXT NOT NULL)"
            )

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=0.1)
        try:
            with db:
                yield db
        finally:
            db.close()

    def append(self, events):
        if not events:
            return
        with self.connect() as db:
            db.executemany(
                "INSERT INTO events(scope,expires,payload) VALUES(?,?,?)",
                [
                    (self.scope, e["expires_at"], json.dumps(e, separators=(",", ":")))
                    for e in events[:20]
                ],
            )
            db.execute(
                "DELETE FROM events WHERE expires<=? OR seq<=(SELECT COALESCE(MAX(seq),0)-1024 FROM events)",
                (time.time(),),
            )

    def tail(self, cursor):
        with self.connect() as db:
            high_row = db.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='events'"
            ).fetchone()
            high = high_row[0] if high_row else 0
            # Read only the newest bounded tail; expose loss, never fake completeness.
            low = max(cursor, high - 256)
            rows = db.execute(
                "SELECT seq,expires,payload FROM events WHERE scope=? AND seq>? AND seq<=? ORDER BY seq LIMIT 256",
                (self.scope, low, high),
            ).fetchall()
        now = time.time()
        gap = low > cursor or any(expiry <= now for _, expiry, _ in rows)
        return (
            high,
            [json.loads(payload) for _, expiry, payload in rows if expiry > now],
            gap,
        )


def record(service, operation, args, result, mutation):
    """Best-effort post-dispatch observation, never allowed to fail/retry a write."""
    if not enabled():
        return
    store = service.store
    if (
        getattr(getattr(store, "_transaction_state", None), "connection", None)
        is not None
    ):
        return  # Caller-owned transactions have not committed.
    now = time.time()
    events = []
    if operation in READS and isinstance(result, dict):
        for row in result.get("results", [])[:20]:
            if (
                not isinstance(row, dict)
                or not isinstance(row.get("id"), str)
                or not isinstance(row.get("citation"), dict)
            ):
                continue
            if (
                row["citation"].get("fact_id") != row["id"]
                or row.get("namespace") != store.namespace
            ):
                continue
            workspace = row.get("workspace", store.workspace)
            events.append(
                {
                    "id": uuid.uuid4().hex,
                    "operation": operation,
                    "kind": "read",
                    "node": node_id(store, "memory", row["id"], workspace),
                    "citation": node_id(store, "citation", row["id"], workspace),
                    "binding": row.get("provenance_hash"),
                    "occurred_at": now,
                    "expires_at": now + 10,
                }
            )
    else:
        from contracts.operations import REGISTRY

        spec = REGISTRY.get(operation)
        if not spec or not spec.mutating or not isinstance(args, dict):
            return
        if operation in {"remember", "correct", "forget", "retention_execute"} and (
            not mutation or mutation.get("commit") != "committed_new"
        ):
            return
        ident = (
            (result.get("memory_id") or result.get("id"))
            if isinstance(result, dict)
            else None
        )
        ident = ident or args.get("id")
        if isinstance(ident, str) and 0 < len(ident) <= 256:
            events.append(
                {
                    "id": uuid.uuid4().hex,
                    "operation": operation,
                    "kind": "change",
                    "node": node_id(store, "memory", ident),
                    "committed": bool(
                        mutation and mutation.get("commit") == "committed_new"
                    ),
                    "occurred_at": now,
                    "expires_at": now + 10,
                }
            )
    if events:
        Journal(store).append(events)


class CollectionStreams:
    """Bounded per-credential leases, reauthorized before every returned frame."""

    def __init__(self, service):
        self.service = service
        self.lock = threading.RLock()
        self.subscriptions = {}

    def _auth(self, principal, token):
        if not enabled():
            raise ValueError("collection streaming disabled")
        try:
            current = self.service.security.authenticate(token)
            if current != principal:
                raise PermissionError("unauthorized")
        except Exception:
            owner = hashlib.sha256(token.encode()).hexdigest()
            with self.lock:
                self.subscriptions = {
                    k: v for k, v in self.subscriptions.items() if v["owner"] != owner
                }
            raise
        CredentialRegistry.require(current, "agent", self.service.store.workspace)

    def _whole_graph(self, principal):
        # Metadata-only bounded admission, in one authoritative read snapshot.
        # Inventory may include legacy records; receipts require ordinary gates.
        from palimpsest.retrieval import support_decision
        store = self.service.store
        with store.read_session(), store._connection() as db:
            scope, params = store._candidate_scope_sql(principal)
            temporal = store._temporal_eligibility_sql()
            gates = " AND ".join(expr for _, expr in store._candidate_policy_stages("m.status='active'", temporal))
            now = store._now(db)
            deadline = time.monotonic()+.5
            db.set_progress_handler(lambda:int(time.monotonic()>=deadline), 2000)
            try:
                columns = ['id','namespace','workspace','source','category','status','superseded_by','t_valid','t_invalid','created_at','support_score','provenance_complete','visibility','owner_agent','owner_deployment','provenance_status','provenance_ref','provenance_hash','provenance_version','stale_status','stale_checked_at','stale_source_hash','stale_source_version','conflict_status','conflict_group','vector_revision']
                select = ','.join('m."'+c+'"' for c in columns)
                where = f"{scope} AND m.status='active' AND m.source!='canary'"
                byte_expr = '+'.join('COALESCE(length(CAST(m."'+c+'" AS BLOB)),0)' for c in columns)
                admission = db.execute(f"SELECT count(*),COALESCE(sum(bytes),0) FROM (SELECT {byte_expr} AS bytes FROM memories m WHERE {where} LIMIT 10001)",params).fetchone()
                if admission[0]>10000 or admission[1]>4000000:raise ValueError("whole stream metadata capacity exceeded")
                rows = db.execute(f"SELECT {select}, ({gates}) AS receipt_eligible FROM memories m WHERE {scope} AND m.status='active' AND m.source!='canary' ORDER BY m.id LIMIT 10001", (now,now,now,0,*params)).fetchall()
                if len(rows)>10000:raise ValueError("whole stream admission capacity exceeded")
                if sum(sum(len(str(v)) for v in row if v is not None) for row in rows)>4000000:raise ValueError("whole stream metadata capacity exceeded")
                nodes=[];fingerprints=[];inventory_ids=[]
                for raw in rows:
                    if time.monotonic()>=deadline:raise ValueError("whole stream admission deadline exceeded")
                    row=dict(raw);mid=node_id(store,'memory',row['id'],row['workspace']);inventory_ids.append(mid)
                    fingerprints.append(dict(row))
                    if row['receipt_eligible'] and support_decision(row,threshold=store.support_threshold).supported:
                        nodes.extend([{'id':mid,'type':'memory'},{'id':node_id(store,'citation',row['id'],row['workspace']),'type':'citation','content_sha256':row.get('provenance_hash')}])
                from .knowledge_sources import source_collection_fingerprint
                knowledge = source_collection_fingerprint(db, store.namespace, store.workspace, principal)
                if knowledge is not None:
                    fingerprints.append({'knowledge_sources': knowledge})
            finally:db.set_progress_handler(None,0)
        fingerprint=hashlib.sha256(json.dumps(fingerprints,sort_keys=True,default=str).encode()).hexdigest()
        return {'nodes':nodes,'inventory_nodes':inventory_ids,'fingerprint':fingerprint}

    def _graph(self, page, principal):
        if page==0:return self._whole_graph(principal)
        return self.service.dispatch(
            "brain_map",
            {
                "query": "",
                "overview_page": page,
                "max_nodes": 120,
                "max_edges": 240,
                "max_bytes": 50000,
            },
            principal=principal,
        )

    def execute(self, body, principal, token, *, wait=2):
        self._auth(principal, token)
        if not isinstance(body, dict):
            raise ValueError("invalid collection subscription")
        action = body.get("action")
        expected = (
            {"action", "overview_page"}
            if action == "open"
            else {"action", "subscription_id"}
        )
        if (
            not isinstance(action, str)
            or action not in {"open", "poll", "close"}
            or set(body) != expected
        ):
            raise ValueError("invalid collection subscription")
        owner = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            self.subscriptions = {
                k: v
                for k, v in self.subscriptions.items()
                if v["expires"] > time.monotonic()
            }
            if action == "open":
                page = body["overview_page"]
                if type(page) is not int or not 0 <= page <= 100000:
                    raise ValueError("invalid overview position")
                if (
                    len(self.subscriptions) >= 32
                    or sum(s["owner"] == owner for s in self.subscriptions.values())
                    >= 4
                ):
                    raise ValueError("collection stream capacity reached")
                journal = Journal(self.service.store)
                cursor, _, _ = journal.tail(0)
                graph = self._graph(page, principal)
                self._auth(principal, token)
                ident = uuid.uuid4().hex
                self.subscriptions[ident] = {
                    "owner": owner,
                    "principal": principal,
                    "page": page,
                    "graph": graph,
                    "cursor": cursor,
                    "journal": journal,
                    "checked": time.monotonic(),
                    "expires": time.monotonic() + 60,
                    "poll_lock": threading.Lock(),
                }
                if page==0:
                    return {"version":"collection-stream-v1","kind":"heartbeat","subscription_id":ident,"population":"whole-authorized-inventory","inventory_fingerprint":graph["fingerprint"],"inventory_resync":False,"gap":True,"history_complete":False}
                return {
                    "version": "collection-stream-v1",
                    "kind": "snapshot",
                    "subscription_id": ident,
                    "graph": graph,
                    "gap": True,
                    "history_complete": False,
                }
            ident = body.get("subscription_id")
            sub = self.subscriptions.get(ident) if isinstance(ident, str) else None
            if not sub or sub["owner"] != owner or sub["principal"] != principal:
                raise KeyError("collection subscription not found")
            if action == "close":
                del self.subscriptions[ident]
                return {"closed": True}
        if not sub["poll_lock"].acquire(blocking=False):
            raise ValueError("collection poll already active")
        try:
            return self._poll(ident, sub, principal, token, wait)
        finally:
            sub["poll_lock"].release()

    def _poll(self, ident, sub, principal, token, wait):
        deadline = time.monotonic() + max(0, min(wait, 2))
        while True:
            high, events, gap = sub["journal"].tail(sub["cursor"])
            if high != sub["cursor"] or time.monotonic() >= deadline:
                break
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        # Expiry and permissions can change without journal writes; recheck each poll.
        graph = self._graph(sub["page"], principal)
        self._auth(principal, token)
        visible = {n["id"] for n in graph["nodes"]}
        previous = {n["id"] for n in sub["graph"]["nodes"]}
        citations = {
            n["id"]: n.get("content_sha256")
            for n in graph["nodes"]
            if n["type"] == "citation"
        }
        receipts = []
        changes = []
        for event in events:
            if not (0 <= time.time() - event["occurred_at"] < 10):
                continue
            if (
                event["kind"] == "read"
                and event["node"] in visible
                and event["citation"] in visible
                and event["binding"] == citations.get(event["citation"])
            ):
                edge = {
                    "source": event["node"],
                    "target": event["citation"],
                    "relation": "provenance",
                    "basis": "recorded",
                    "evidence_binding": hashlib.sha256(
                        json.dumps(event, sort_keys=True).encode()
                    ).hexdigest(),
                }
                receipts.append(
                    {
                        "id": event["id"],
                        "operation_class": "search",
                        "observed_operation": event["operation"],
                        "phase": "returned_evidence",
                        "path_kind": "returned_citation_not_traversal",
                        "occurred_at": event["occurred_at"],
                        "expires_at": event["expires_at"],
                        "node_ids": [event["node"], event["citation"]],
                        "edges": [edge],
                        "mutation_committed": False,
                        "retrieval_path": False,
                    }
                )
            elif event["kind"] == "change" and event["node"] in (set(graph.get('inventory_nodes',visible)) | set(sub['graph'].get('inventory_nodes',previous))):
                changes.append(
                    {
                        "operation": event["operation"],
                        "phase": "committed_new"
                        if event["committed"]
                        else "dispatch_returned",
                        "node_id": event["node"],
                        "occurred_at": event["occurred_at"],
                    }
                )
        changed = graph != sub["graph"]
        with self.lock:
            if (
                self.subscriptions.get(ident) is not sub
                or sub["expires"] <= time.monotonic()
            ):
                raise KeyError("collection subscription expired")
            sub.update(graph=graph, cursor=high, checked=time.monotonic())
        batch = {
            "version": "collection-stream-v1",
            "kind": "snapshot"
            if changed
            else "activity"
            if receipts or changes
            else "heartbeat",
            "gap": gap or len(receipts) > 16 or len(changes) > 16,
            "history_complete": False,
            "activity": {
                "version": "graph-subscription-v1",
                "evidence_paths": True,
                "evidence_semantics": "returned_citation_not_traversal",
                "retrieval_paths": False,
                "events": receipts[:16],
            },
            "changes": changes[:16],
        }
        if sub['page']==0:
            batch['population']='whole-authorized-inventory'
            batch['inventory_resync']=changed
            batch['inventory_fingerprint']=graph['fingerprint']
            if changed:batch['kind']='activity'
        elif changed:
            batch["graph"] = graph
        return batch
