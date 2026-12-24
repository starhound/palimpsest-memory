"""Controlled policy selection on one authorized, read-only query window."""

import hashlib
import json
import sqlite3

from contracts.operations import ContractError

from . import result_diversity
from .freshness import FreshnessPolicy
from palimpsest.domains.storage.security import CredentialRegistry
from palimpsest.store import SearchCapacityError

MAX_OUTPUT_BYTES = 32768
MAX_ROW_BYTES = 16384
MAX_WORK = 32768
MAX_SQL_STEPS = 200000
DIVERSITY_VERSIONS = (
    "result-diversity-v1",
    "result-diversity-v2",
    "result-diversity-v3",
    "result-diversity-v4",
)


class Incomplete(Exception):
    pass


def _encoded(value):
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()


def _hash(value):
    return hashlib.sha256(_encoded(value)).hexdigest()


def _limits_available(db):
    return callable(getattr(db, "setlimit", None)) and callable(
        getattr(db, "getlimit", None)
    )


def _policy(value, limit, candidate_limit):
    if (
        not isinstance(value, dict)
        or len(value) > 2
        or set(value) - {"version", "relevance_floor"}
    ):
        raise ContractError("unsupported comparison policy")
    if value.get("version") == "lexical-v1":
        if set(value) != {"version"}:
            raise ContractError("lexical-v1 accepts only its version")
        return {"version": "lexical-v1"}
    if value.get("version") not in DIVERSITY_VERSIONS:
        raise ContractError("unsupported comparison policy")
    try:
        policy = result_diversity.validate_policy(
            dict(value, candidate_limit=candidate_limit), limit
        )
        if "version" not in value:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ContractError("unsupported comparison policy") from None
    return {key: policy[key] for key in ("version", "relevance_floor")}


class Budget:
    def __init__(self, work, sql):
        self.work_limit = work
        self.sql_limit = sql
        self.work = self.sql = 0
        self.reason = None
        self.write_refused = False

    def charge(self):
        if self.work >= self.work_limit:
            self.reason = "work_limit"
            raise Incomplete
        self.work += 1

    def progress(self):
        self.sql += 100
        if self.sql >= self.sql_limit:
            self.reason = "sql_step_limit"
            return 1
        return 0

    def authorize(self, action, first, second, database, trigger):
        allowed = {
            sqlite3.SQLITE_SELECT,
            sqlite3.SQLITE_READ,
            sqlite3.SQLITE_FUNCTION,
            getattr(sqlite3, "SQLITE_RECURSIVE", -1),
        }
        if action in allowed:
            return sqlite3.SQLITE_OK
        if (
            action == sqlite3.SQLITE_PRAGMA
            and first == "data_version"
            and second is None
        ):
            return sqlite3.SQLITE_OK  # FTS5 reads its source generation.
        self.write_refused = True
        return sqlite3.SQLITE_DENY


def _arm(rows, policy, limit, candidate_limit, budget):
    budget.charge()
    if policy["version"] == "lexical-v1":
        selected = rows[:limit]
    else:
        selected = result_diversity.select(
            rows,
            limit,
            dict(policy, candidate_limit=candidate_limit),
            work_check=budget.charge,
        )
    results = []
    for rank, row in enumerate(selected, 1):
        budget.charge()
        if not isinstance(row["id"], str) or len(row["id"].encode()) > 128:
            budget.reason = "result_metadata_limit"
            raise Incomplete
        reasons = {"selection": "lexical_order"}
        if policy["version"] != "lexical-v1":
            reasons = {
                "selection": "diversity_presentation",
                "source_policy": "exact_label_not_verified_independence",
            }
            for key in (
                "relative_relevance",
                "same_source_near_duplicates",
                "same_source_results",
            ):
                reasons[key] = row["diversity"][key]
        results.append({"id": row["id"], "rank": rank, "reasons": reasons})
    return {"policy": policy, "results": results}


def compare(
    store,
    query,
    left_policy,
    right_policy,
    limit=5,
    candidate_limit=256,
    work_limit=MAX_WORK,
    sql_step_limit=MAX_SQL_STEPS,
    as_of=None,
    prefetch=False,
    *,
    principal=None,
):
    CredentialRegistry.require(principal, "admin", store.workspace)
    try:
        query_bytes = query.encode("utf-8") if isinstance(query, str) else b""
    except UnicodeError:
        raise ContractError("query must be valid UTF-8 text") from None
    if (
        not isinstance(query, str)
        or not query.strip()
        or len(query_bytes) > 2048
        or type(prefetch) is not bool
    ):
        raise ContractError(
            "comparison requires a nonempty query of at most 2048 bytes and boolean prefetch"
        )
    for value, low, high in (
        (limit, 1, 20),
        (candidate_limit, 1, 256),
        (work_limit, 1, MAX_WORK),
        (sql_step_limit, 100, MAX_SQL_STEPS),
    ):
        if type(value) is not int or not low <= value <= high:
            raise ContractError("invalid comparison budget")
    if as_of is not None and (not isinstance(as_of, str) or len(as_of) > 128):
        raise ContractError("as_of must be a bounded ISO 8601 timestamp")
    if limit > candidate_limit:
        raise ContractError("limit exceeds the common candidate window")
    policies = [
        _policy(value, limit, candidate_limit) for value in (left_policy, right_policy)
    ]
    if (
        getattr(store._transaction_state, "connection", None) is not None
        or getattr(store._session_state(), "db", None) is not None
    ):
        raise ContractError("comparison requires an independent read snapshot")
    freshness = store.freshness_policy
    if (
        len(freshness.version) > 128
        or len(freshness.rules) > 100
        or any(
            len(rule[key]) > 128
            for rule in freshness.rules
            for key in ("category", "source_type")
        )
    ):
        raise ContractError("current freshness policy exceeds comparison work bounds")
    budget = Budget(work_limit, sql_step_limit)
    with store.read_session(), store._connection() as db:
        if not _limits_available(db):
            raise ContractError(
                "bounded comparison requires Python 3.11+ SQLite limit support"
            )
        instant = FreshnessPolicy._timestamp(
            as_of if as_of is not None else store._now(db)
        )
        if instant is None:
            raise ContractError("as_of must be a valid ISO 8601 timestamp")
        fixed = instant.isoformat()
        report = {
            "version": "retrieval-policy-comparison-v1",
            "query_sha256": hashlib.sha256(query_bytes).hexdigest(),
            "as_of": fixed,
            "corpus_revision": None,
            "revision_kind": "authorized-query-window-sha256-not-global-commit-number",
            "scope": {"namespace": store.namespace, "workspace": store.workspace},
            "budget": {
                "candidate_limit": candidate_limit,
                "work_limit": work_limit,
                "sql_step_limit": sql_step_limit,
                "row_bytes": MAX_ROW_BYTES,
            },
            "coverage": "controlled-query-window-not-default-hybrid-or-full-store-replay",
            "arms": {
                name: {"policy": policy, "results": []}
                for name, policy in zip(("left", "right"), policies, strict=True)
            },
            "deltas": [],
            "complete": False,
            "truncation_reasons": [],
            "content_included": False,
            "quality_judgment": "not_evaluated",
        }
        old_limit = db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_ROW_BYTES)
        db.set_authorizer(budget.authorize)
        db.set_progress_handler(budget.progress, 100)
        try:
            rows = store._search(
                query,
                limit=limit,
                prefetch=prefetch,
                as_of=fixed,
                resolve=False,
                principal=principal,
                _exhaustive_limit=candidate_limit,
                _work_check=budget.charge,
            )
            # Bind the actual authorized window, including witnesses and ranking
            # scores. Both selectors consume this same materialized snapshot.
            ids = sorted(
                {row["id"] for row in rows}
                | {
                    ident
                    for row in rows
                    for ident in row.get("query_support_evidence_ids", [])
                }
            )
            revisions = []
            if ids:
                marks = ",".join("?" for _ in ids)
                revisions = [
                    tuple(row)
                    for row in db.execute(
                        f"SELECT id,vector_revision FROM memories WHERE id IN ({marks}) ORDER BY id",
                        ids,
                    )
                ]
            identity = db.execute(
                "SELECT value FROM schema_meta WHERE key='database_id'"
            ).fetchone()[0]
            report["corpus_revision"] = _hash(
                {
                    "database": identity,
                    "scope": report["scope"],
                    "query": report["query_sha256"],
                    "instant": fixed,
                    "freshness": [freshness.version, freshness.rules],
                    "support": [store.support_threshold, store.threshold_version],
                    "revisions": revisions,
                    "ordered_rows": [
                        (
                            row["id"],
                            row["score"],
                            row.get("query_support_evidence_ids", []),
                        )
                        for row in rows
                    ],
                }
            )
            arms = {
                name: _arm(rows, policy, limit, candidate_limit, budget)
                for name, policy in zip(("left", "right"), policies, strict=True)
            }
            if store.freshness_policy is not freshness:
                budget.reason = "policy_changed"
                raise Incomplete
            ranks = [
                {row["id"]: row["rank"] for row in arms[name]["results"]}
                for name in ("left", "right")
            ]
            deltas = []
            for ident in sorted(set(ranks[0]) | set(ranks[1])):
                budget.charge()
                left, right = ranks[0].get(ident), ranks[1].get(ident)
                deltas.append(
                    {
                        "id": ident,
                        "left_rank": left,
                        "right_rank": right,
                        "rank_delta": left - right
                        if left is not None and right is not None
                        else None,
                    }
                )
            report.update(arms=arms, deltas=deltas, complete=True)
        except SearchCapacityError:
            budget.reason = "candidate_limit"
        except Incomplete:
            pass
        except sqlite3.Error as exc:
            if budget.write_refused:
                budget.reason = "write_refused"
            elif budget.reason != "sql_step_limit":
                if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_TOOBIG:
                    budget.reason = "row_size_limit"
                else:
                    raise ContractError("retrieval comparison refused") from None
        except (ValueError, TypeError, OverflowError):
            raise ContractError("retrieval comparison refused") from None
        finally:
            db.set_progress_handler(None, 0)
            db.set_authorizer(None)
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, old_limit)
    if budget.reason:
        report["truncation_reasons"] = [budget.reason]
    if len(_encoded(report)) > MAX_OUTPUT_BYTES:
        report.update(complete=False, deltas=[], truncation_reasons=["output_limit"])
    if not report["complete"]:
        for arm in report["arms"].values():
            arm["results"] = []
    if len(_encoded(report)) > MAX_OUTPUT_BYTES:
        raise ContractError("comparison metadata exceeds output limit")
    return report
