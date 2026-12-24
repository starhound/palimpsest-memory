"""Complete lexical snapshots within explicit capacity/work budgets, or refusal."""
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time

from contracts.operations import ContractError, AuthorizationError
from .freshness import FreshnessPolicy
from palimpsest.retrieval import QUERY_SUPPORT_VERSION, support_decision
from palimpsest.store import SearchCapacityError, validate_string, validate_time

ORDER_VERSION = "lexical-snapshot-v2"
TTL_SECONDS = 300
MAX_SNAPSHOTS = 16
MAX_RESULTS = 10000
MAX_SNAPSHOT_BYTES = 1024 * 1024
MAX_VM_STEPS = 2_000_000
MAX_REQUEST_SECONDS = 2


class CursorError(ContractError):
    status = 409
    code = "cursor_invalid"

    def as_error(self):
        error = {"code": self.code, "message": str(self)}
        if hasattr(self, "restart"):
            error["restart"] = self.restart
        return error


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS search_page_state (singleton INTEGER PRIMARY KEY CHECK(singleton=1), secret BLOB NOT NULL, epoch INTEGER NOT NULL, highwater INTEGER NOT NULL)")
    db.execute("INSERT OR IGNORE INTO search_page_state VALUES(1,?,0,0)", (secrets.token_bytes(32),))
    db.execute("CREATE TABLE IF NOT EXISTS search_page_snapshots (id TEXT PRIMARY KEY, binding TEXT NOT NULL, epoch INTEGER NOT NULL, expires REAL NOT NULL, effective_at TEXT NOT NULL, items TEXT NOT NULL)")
    # Changes anywhere in these dependencies conservatively refuse every cursor.
    # Inserts of new memories do not change an already materialized ordering.
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ("memories", "memory_entities", "retention", "fact_trust", "fact_trust_events",
                  "fact_rehearsal", "fact_rehearsal_events", "citations", "canaries",
                  "principals", "credentials", "principal_workspaces"):
        if table not in tables:
            continue
        events = ("UPDATE", "DELETE") if table == "memories" else ("INSERT", "UPDATE", "DELETE")
        for event in events:
            condition = ""
            if table == "memory_entities" and event == "INSERT":
                condition = " WHEN (SELECT rowid FROM memories WHERE id=NEW.memory_id) <= (SELECT highwater FROM search_page_state WHERE singleton=1)"
            if table == "memories" and event == "UPDATE":
                # Insert initializes vector_revision by UPDATE. The new row
                # cannot belong to a materialized snapshot; do not invalidate it.
                condition = " WHEN OLD.rowid <= (SELECT highwater FROM search_page_state WHERE singleton=1)"
            name = f"search_page_{table}_{event.lower()}"
            statement = f"CREATE TRIGGER {name} AFTER {event} ON {table}{condition} BEGIN UPDATE search_page_state SET epoch=epoch+1 WHERE singleton=1; END"
            previous = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)).fetchone()
            if previous is None or previous[0] != statement:
                db.execute(f"DROP TRIGGER IF EXISTS {name}")
                db.execute(statement)


def _authorize(db, store, principal):
    if principal is None:
        return
    if principal.workspace != store.workspace:
        raise AuthorizationError("workspace not permitted")
    if not hasattr(principal, "credential_id"):
        return  # Trusted local Identity, not a remotely supplied principal.
    row = db.execute("""SELECT p.agent,p.deployment,p.role FROM credentials c
        JOIN principals p ON p.id=c.principal_id
        JOIN principal_workspaces w ON w.principal_id=p.id
        WHERE c.id=? AND p.id=? AND w.workspace=? AND c.revoked_at IS NULL
        AND p.revoked_at IS NULL""", (principal.credential_id, principal.principal_id, principal.workspace)).fetchone()
    if row is None or tuple(row) != (principal.agent, principal.deployment, principal.role):
        raise AuthorizationError("cursor principal no longer authorized")


def _token(secret, ident, offset, binding):
    payload = f"{ident}.{offset}"
    signature = hmac.new(secret, (payload + "." + binding).encode(), hashlib.sha256).hexdigest()
    return payload + "." + signature


def _hydrate(store, db, items, principal, as_of, effective_at, prefetch):
    # Validate the entire snapshot, including already returned rows and witnesses.
    # Never silently drop a changed/dead witness or an inaccessible later result.
    ids = sorted({item["id"] for item in items} | {
        ident for item in items for ident in item.get("query_support_evidence_ids", [])})
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    records = {r["id"]: dict(r) for r in db.execute(f"SELECT * FROM memories WHERE id IN ({marks})", ids)}
    expected = {item['id']: item['_snapshot_revision'] for item in items}
    if set(expected) != set(ids) or any(ident not in records or
            records[ident]['vector_revision'] != expected[ident] for ident in ids):
        # REPLACE can bypass SQLite DELETE triggers with recursive_triggers off.
        # The existing insert/ABA revision fence still changes; never hydrate a
        # replacement under an old row's ranking or query-support annotations.
        raise CursorError('snapshot revision changed; restart search')
    now = store._now(db)
    reference = as_of or now
    temporal = store._temporal_eligibility_sql()
    eligible = {r[0] for r in db.execute(f"""SELECT m.id FROM memories m
        WHERE m.id IN ({marks}) AND m.namespace=? AND m.workspace IN (?, 'global')
        AND (m.visibility='global' OR (m.visibility='workspace' AND m.workspace IN (?, 'global'))
             OR (m.visibility IN ('agent','private') AND m.owner_agent=? AND m.owner_deployment=?))
        AND (m.status='active' OR (m.status='superseded' AND m.t_invalid IS NOT NULL AND EXISTS (
            SELECT 1 FROM memories s WHERE s.id=m.superseded_by AND s.parent_id=m.id
            AND s.namespace=m.namespace AND s.workspace=m.workspace)))
        AND {temporal} AND NOT EXISTS (SELECT 1 FROM retention ret WHERE ret.fact_id=m.id
            AND ret.expires_at IS NOT NULL AND (palimpsest_instant(ret.expires_at) IS NULL OR palimpsest_instant(ret.expires_at)<=palimpsest_instant(?)))
        AND m.category NOT IN ('secret','prompt_injection','do_not_remember','deleted','query_negative')
        AND (m.memory_type!='preference' OR m.preference_state='active') AND m.source!='canary'
        AND (?=0 OR m.category!='operational')""",
        [*ids, store.namespace, store.workspace, principal.workspace if principal else store.workspace,
         principal.agent if principal else '', principal.deployment if principal else '',
         reference, reference, reference, now, int(prefetch)])}
    if eligible != set(ids):
        raise CursorError("snapshot eligibility changed; restart search")
    for record in records.values():
        if not support_decision(record, threshold=store.support_threshold,
                threshold_version=store.threshold_version, applicable_revision=True).supported:
            raise CursorError("snapshot support changed; restart search")
        if store.freshness_policy.assess(record)["freshness_suppressed"]:
            raise CursorError("snapshot freshness expired; restart search")
    entities = store._entities_of(db, ids)
    trust = store._trust_details_of(db, ids)
    results = []
    for item in items:
        row = dict(records[item["id"]])
        row.update({k: v for k, v in item.items() if k != '_snapshot_revision'})
        decision = support_decision(row, threshold=store.support_threshold,
            threshold_version=store.threshold_version, applicable_revision=True)
        row.update(support_score=decision.support_score,
                   provenance_complete=decision.provenance_complete,
                   threshold_version=decision.threshold_version)
        row.update(store.freshness_policy.assess(row, as_of=effective_at))
        row["entities"] = entities[row["id"]]
        row["trust"] = trust[row["id"]]["trust"]
        row["trust_evidence_count"] = trust[row["id"]]["evidence_count"]
        row["citation"] = store._retrieval_citation(row)
        results.append(row)
    return results


def search_page(store, query, limit=20, cursor=None, as_of=None, prefetch=False, resolve=True, principal=None,
                diversity_policy=None, normalization_policy=None, typo_policy=None, expansion_policy=None):
    try:
        return _search_page(store, query, limit, cursor, as_of, prefetch, resolve, principal,
                            diversity_policy, normalization_policy, typo_policy, expansion_policy)
    except CursorError as exc:
        if cursor is not None:
            # _search_page validates these public values before any CursorError.
            # Never recover a query from the opaque token or saved snapshot; a
            # changed request is guidance for THAT request, not the old binding.
            restart = {
                "version": "cursor-restart-v1", "action": "restart_search",
                "operation": "search_page",
                "args": {"query": query, "limit": limit, "as_of": as_of,
                         "prefetch": prefetch, "resolve": resolve},
                "parameters_source": "current_validated_request",
                "snapshot_parameters_recovered": False,
                "discard_previous_results": True, "continuation": False,
                "automatic_retry": False,
            }
            # Bound the exact standalone guidance JSON (sorted compact keys,
            # ensure_ascii=True), not query characters or whole adapter envelopes.
            if len(_json(restart).encode("utf-8")) > 65536:
                restart.update(action="resubmit_search_parameters", args=None)
            exc.restart = restart
        raise


def _search_page(store, query, limit=20, cursor=None, as_of=None, prefetch=False, resolve=True, principal=None,
                 diversity_policy=None, normalization_policy=None, typo_policy=None, expansion_policy=None):
    if expansion_policy is not None:
        raise ValueError('expansion_policy is not supported by search_page')
    if typo_policy is not None:
        raise ValueError('typo_policy is not supported by search_page')
    if normalization_policy is not None:
        raise ValueError('normalization_policy is not supported by search_page')
    if diversity_policy is not None:
        raise ValueError('diversity_policy is not supported by search_page')
    validate_string(query, "query")
    if len(query.encode()) > 8192:
        raise ValueError("query exceeds 8192 bytes")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    if type(prefetch) is not bool or type(resolve) is not bool:
        raise ValueError("prefetch and resolve must be booleans")
    validate_time(as_of, "as_of")
    if as_of is not None and FreshnessPolicy._timestamp(as_of) is None:
        raise ValueError("as_of must be a valid ISO 8601 timestamp")
    if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 160):
        raise CursorError("invalid cursor")
    principal_limit = os.environ.get("PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT", "4")
    if principal_limit not in {str(i) for i in range(1, 17)}:
        raise ValueError("PALIMPSEST_SEARCH_PAGE_PRINCIPAL_LIMIT must be an integer from 1 to 16")
    principal_limit = int(principal_limit)
    actor = None if principal is None else {k: getattr(principal, k, None) for k in (
        "agent", "deployment", "workspace", "role", "principal_id", "credential_id")}
    binding = hashlib.sha256(_json({"query": query, "limit": limit, "as_of": as_of,
        "prefetch": prefetch, "resolve": resolve, "namespace": store.namespace,
        "workspace": store.workspace, "actor": actor, "order": ORDER_VERSION,
        "freshness": [store.freshness_policy.version, store.freshness_policy.rules],
        "query_support": QUERY_SUPPORT_VERSION,
        "support": [store.support_threshold, store.threshold_version]}).encode()).hexdigest()
    # Bounded transactions per request, never one spanning pages. Serialize
    # materialization with mutation so rows and their dependency epoch agree.
    # Cleanup commits even if a subsequent expired/tampered cursor is refused.
    with store.transaction() as db:
        _schema(db)
        db.execute("DELETE FROM search_page_snapshots WHERE expires<=?", (time.time(),))
    with store.transaction() as db:
        _authorize(db, store, principal)
        state = db.execute("SELECT * FROM search_page_state WHERE singleton=1").fetchone()
        secret, epoch = state["secret"], state["epoch"]
        # The credential still binds the cursor, but rotation/role/workspace/query
        # changes must not mint a new quota bucket for an authenticated principal.
        if principal is None:
            owner = ["trusted-local-anonymous"]
        elif hasattr(principal, "principal_id"):
            owner = ["authenticated", principal.principal_id]
        else:
            owner = ["trusted-local", principal.agent, principal.deployment]
        owner_prefix = "quota-v1:" + hmac.new(
            secret, _json(owner).encode(), hashlib.sha256).hexdigest() + ":"
        # Reuse the opaque binding column; no raw identity/query or new schema.
        # Old 64-byte bindings are unattributed and retain aggregate occupancy.
        binding = owner_prefix + binding
        started, steps = time.monotonic(), 0
        def budget():
            nonlocal steps
            steps += 1000
            return int(steps > MAX_VM_STEPS or time.monotonic() - started > MAX_REQUEST_SECONDS)
        def check_work():
            if time.monotonic() - started > MAX_REQUEST_SECONDS:
                raise CursorError('search exceeded work budget; narrow query')
        db.set_progress_handler(budget, 1000)
        try:
            if budget():
                raise CursorError("search exceeded work budget; narrow query")
            offset = 0
            if cursor is not None:
                try:
                    ident, raw_offset, signature = cursor.split(".")
                    offset = int(raw_offset)
                    if len(ident) != 32 or any(c not in "0123456789abcdef" for c in ident) or str(offset) != raw_offset:
                        raise ValueError()
                except (ValueError, TypeError):
                    raise CursorError("invalid cursor") from None
                if not hmac.compare_digest(cursor, _token(secret, ident, offset, binding)):
                    raise CursorError("invalid cursor or search binding")
                snapshot = db.execute("SELECT * FROM search_page_snapshots WHERE id=?", (ident,)).fetchone()
                if snapshot is None or snapshot["expires"] <= time.time():
                    raise CursorError("snapshot expired or evicted; restart search")
                if snapshot["binding"] != binding or snapshot["epoch"] != epoch:
                    raise CursorError("snapshot changed; restart search")
                items = json.loads(snapshot["items"])
                if offset <= 0 or offset >= len(items) or offset % limit:
                    raise CursorError("invalid cursor offset")
                effective_at, expires = snapshot["effective_at"], snapshot["expires"]
            else:
                effective_at = as_of or store._now(db)
                results = store._search(query, limit=1000, prefetch=prefetch,
                    as_of=as_of, resolve=resolve, principal=principal,
                    _policy_time=effective_at, _exhaustive_limit=MAX_RESULTS,
                    _work_check=check_work)
                # Keep only ranking/support annotations and IDs, not copies of
                # memory content, raw sources or provenance. Hydrate under guard.
                columns = {r[1] for r in db.execute("PRAGMA table_info(memories)")}
                omit = columns | {"entities", "citation", "trust", "trust_evidence_count"}
                items = [dict({k: v for k, v in row.items() if k not in omit
                    and not k.startswith("freshness_")}, id=row["id"],
                    _snapshot_revision=row['vector_revision']) for row in results]
                payload = _json(items)
                if len(payload.encode()) > MAX_SNAPSHOT_BYTES:
                    raise CursorError("snapshot metadata exceeds storage budget; narrow query")
                ident, expires = secrets.token_hex(16), time.time() + TTL_SECONDS
                db.execute("UPDATE search_page_state SET highwater=max(highwater,coalesce((SELECT max(rowid) FROM memories),0)) WHERE singleton=1")
                if len(items) > limit:
                    owned = db.execute("SELECT count(*) FROM search_page_snapshots WHERE substr(binding,1,?)=?",
                        (len(owner_prefix), owner_prefix)).fetchone()[0]
                    total = db.execute("SELECT count(*) FROM search_page_snapshots").fetchone()[0]
                    if owned >= principal_limit or total >= MAX_SNAPSHOTS:
                        # Same outward refusal for either bound; never replace an
                        # occupied snapshot belonging to this or another caller.
                        raise CursorError("snapshot capacity unavailable; retry after expiry")
                    db.execute("INSERT INTO search_page_snapshots VALUES(?,?,?,?,?,?)",
                        (ident, binding, epoch, expires, effective_at, payload))
            results = _hydrate(store, db, items, principal, as_of, effective_at, prefetch)
            if budget():
                raise CursorError("search exceeded work budget; narrow query")
            end = min(offset + limit, len(results))
            return {"results": results[offset:end],
                "snapshot_transition": "new_snapshot" if cursor is None else "continuation",
                "next_cursor": _token(secret, ident, end, binding) if end < len(results) else None,
                "snapshot_expires_at": expires, "snapshot_result_count": len(results),
                "candidate_window": "exhaustive_within_snapshot_budget", "max_snapshot_results": MAX_RESULTS,
                "ordering_version": ORDER_VERSION, "as_of": effective_at,
                "retrieval_status": "supported" if results else "insufficient_evidence",
                "abstention_reason": None if results else "no_eligible_evidence",
                "retrieval_metadata_version": "retrieval-v2"}
        except SearchCapacityError as exc:
            raise CursorError(str(exc)) from None
        except sqlite3.OperationalError as exc:
            if "interrupt" in str(exc):
                raise CursorError("search exceeded work budget; narrow query") from None
            raise
        finally:
            db.set_progress_handler(None, 0)
