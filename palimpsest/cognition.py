"""Opt-in cognition over a deliberately small, pinned working set. No automatic capture."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

from . import capture_consent
from .cognition_output import public_result
from .authority_client import AuthorityClient, AuthorityClientError
from .retrieval import support_decision
from .security import AuthenticationError, CredentialRegistry
from .temporal import instant_value
from .store import Store


class _Unavailable(Exception):
    pass


class _Invalidated(_Unavailable):
    """An authenticated snapshot disproved an exact binding, not an outage."""

    def __init__(self, scope, records):
        super().__init__()
        self.scope, self.records = scope, records


def _digest(*parts):
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def _ref(row):
    return {"id": row["id"], "revision": row["revision"]}


class Native:
    """Reauthenticate on each fresh read-only Store snapshot, never a caller's pinned transaction."""

    def __init__(self, store: Store, token: str):
        self._store = Store(
            Path(store._path).resolve(),
            store.namespace,
            store.workspace,
            read_only=True,
            initialize=False,
            service_mode_path=store._service_mode_path,
        )
        self._token = token
        self._store.freshness_policy = store.freshness_policy
        self._store.support_threshold = store.support_threshold
        self._store.threshold_version = store.threshold_version

    def snapshot(self, ids, *, partial=False):
        store = self._store
        with store.read_session(), store.read_connection() as db:
            credentials = CredentialRegistry(store)
            actor = credentials.authenticate(self._token, store.workspace)
            credentials.authorize(actor, "read", store.workspace)
            consent = None
            if db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='capture_consent_events'"
            ).fetchone():
                consent = capture_consent.inspect(
                    store, db, capture_consent.owner_key(store, actor)
                )
            identity = db.execute(
                "SELECT value FROM schema_meta WHERE key='database_id'"
            ).fetchone()
            if not identity or not identity[0]:
                raise _Unavailable
            scope = (
                store.namespace,
                store.workspace,
                _digest("native", identity[0], vars(actor)),
            )
            visibility, params = store._candidate_scope_sql(actor)
            stages = store._candidate_policy_stages(
                "m.status='active'", store._temporal_eligibility_sql()
            )
            policy = " AND ".join(expr for _, expr in stages)
            now = store.clock(db)
            result = []
            for ident in ids:
                row = db.execute(
                    f"""SELECT m.* FROM memories m WHERE m.id=? AND m.workspace=?
                    AND {visibility} AND {policy} AND m.stale_status IN ('current','revalidated')
                    AND (m.conflict_status IS NULL OR m.conflict_status='resolved_winner')""",
                    (ident, store.workspace, *params, now, now, now, 1),
                ).fetchone()
                if not row or (
                    consent
                    and capture_consent.reason(consent, category=row["category"])
                ):
                    if partial:
                        continue
                    raise _Unavailable
                if not support_decision(
                    dict(row),
                    threshold=store.support_threshold,
                    threshold_version=store.threshold_version,
                    applicable_revision=True,
                ).supported:
                    if partial:
                        continue
                    raise _Unavailable
                if store.freshness_policy.assess(dict(row), as_of=now)[
                    "freshness_suppressed"
                ]:
                    if partial:
                        continue
                    raise _Unavailable
                revision = _digest(
                    scope,
                    *(
                        row[k]
                        for k in (
                            "id",
                            "content",
                            "source",
                            "category",
                            "created_at",
                            "t_valid",
                            "t_invalid",
                            "provenance_ref",
                            "provenance_version",
                            "provenance_hash",
                            "stale_source_version",
                            "stale_source_hash",
                            "visibility",
                            "owner_agent",
                            "owner_deployment",
                        )
                    ),
                )
                result.append(dict(id=ident, revision=revision, content=row["content"]))
            return scope, result


class Authority:
    """Read-role MCP only. Inspect supplies scope and content, not temporal eligibility."""

    def __init__(self, endpoint, namespace, workspace, read_token):
        self._client = AuthorityClient(endpoint, namespace, workspace, read_token)
        self._scope = (namespace, workspace, _digest("authority", endpoint, read_token))

    def snapshot(self, ids, *, partial=False):
        client = self._client
        client.health()
        rows = []
        for ident in ids:
            row = client.inspect(ident)
            # Only explicit negative evidence can be skipped. RPC refusals,
            # malformed snapshots and unavailable revision tools fail closed.
            if (
                not isinstance(row, dict)
                or row.get("id", ident) != ident
                or "error" in row
            ):
                raise _Unavailable
            if partial and row.get("status") in (
                "forgotten",
                "deleted",
                "expired",
                "superseded",
                "not_found",
                "revoked",
            ):
                continue
            revision = row.get("revision")
            if (
                row.get("id") != ident
                or not isinstance(row.get("namespace"), str)
                or not row["namespace"]
                or not isinstance(row.get("workspace"), str)
                or not row["workspace"]
                or type(revision) is not int
                or revision < 1
                or row.get("status") != "active"
                or row.get("conflict_status", "missing")
                not in (None, "resolved_winner")
                or row.get("category")
                not in ("general", "user_pref", "fact", "procedure", "preference")
                or not isinstance(row.get("source"), str)
                or row["source"] in ("", "canary")
                or not isinstance(row.get("content"), str)
                or not row["content"].strip()
            ):
                raise _Unavailable
            if (
                row["namespace"] != client.namespace
                or row["workspace"] != client.workspace
            ):
                if partial:
                    continue
                raise _Unavailable
            selected = client.select_retained_revision(ident, revision=revision)
            digest = hashlib.sha256(row["content"].encode()).hexdigest()
            fields = ("id", "revision", "updated_at", "source", "status", "category")
            if (
                any(k not in row or row[k] != selected.get(k) for k in fields)
                or type(selected.get("revision")) is not int
                or selected.get("content_sha256") != digest
                or "t_invalid" not in selected
            ):
                raise _Unavailable
            start = instant_value(selected.get("t_valid"))
            end = instant_value(selected["t_invalid"])
            now = instant_value(datetime.now(timezone.utc).isoformat())
            if start is None or (selected["t_invalid"] is not None and end is None):
                raise _Unavailable
            if start > now or (end is not None and end <= now):
                if partial:
                    continue
                raise _Unavailable
            rows.append(
                dict(
                    id=ident,
                    revision=_digest(self._scope, selected),
                    content=row["content"],
                )
            )
        return self._scope, rows


def sidecar(directory):
    """Open a dedicated private POSIX directory under a trusted parent. Caller closes."""
    root = Path(directory).absolute()
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise PermissionError("private directory required")
    path = root / "cognition.db"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise PermissionError("private regular file required")
    finally:
        os.close(fd)
    db = sqlite3.connect(path)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        return db
    except BaseException:
        db.close()
        raise


def _manifest(db):
    tables = [
        r[0]
        for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'"
        )
    ]
    if not tables:
        return None, []
    if "cog_binding" not in tables or any(
        not re.fullmatch(r"cog_[a-z0-9_]+", t) for t in tables
    ):
        raise ValueError("dedicated sidecar required")
    return db.execute("SELECT owner,refs FROM cog_binding").fetchone(), tables


def _dispatch(db, source, op, data, session):
    binding, tables = _manifest(db)
    if op == "bind":
        if tables:
            raise ValueError("forget existing working set before binding")
        ids = data["ids"]
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= 32
            or not all(isinstance(i, str) and 0 < len(i) <= 256 for i in ids)
            or len(set(ids)) != len(ids)
        ):
            raise ValueError("provide 1–32 distinct source IDs")
        scope, records = source.snapshot(ids)
        refs = list(map(_ref, records))
        db.execute("CREATE TABLE cog_binding(owner TEXT NOT NULL,refs TEXT NOT NULL)")
        db.execute(
            "INSERT INTO cog_binding VALUES(?,?)", (_digest(scope), json.dumps(refs))
        )
        if source.snapshot(ids) != (scope, records):
            raise _Unavailable
        return {"refs": refs}

    if not binding:
        raise ValueError("bind a working set first")
    # A mismatched endpoint must never receive even the IDs of this set.
    owner, _ = source.snapshot([])
    if binding[0] != _digest(owner):
        raise PermissionError("different sidecar owner")
    if op == "forget":
        for table in tables:
            db.execute(f'DROP TABLE "{table}"')  # strict identifier allowlist above
        return {"status": "forgotten"}
    pinned = json.loads(binding[1])
    ids = [r["id"] for r in pinned]

    # Only these operations can rebuild safely from a subset. Never retry a
    # mutation or redact a completed aggregate/ranking in place.
    subset = op in (
        "practice.assess",
        "episodes.recall",
        "episodes.separate",
        "token.search",
    )

    def eligible():
        scope, live = source.snapshot(ids, partial=True)
        if binding[0] != _digest(scope):
            raise PermissionError("different sidecar owner")
        records = [row for row in live if _ref(row) in pinned]
        if not subset and list(map(_ref, records)) != pinned:
            raise _Invalidated(scope, records)
        return scope, records

    snapshot = eligible()
    for _ in range(2 if subset else 1):
        if op == "token.search" and len(snapshot[1]) < len(pinned):
            # Filtering rows cannot undo a missing member's contribution to
            # the shared mean or centroids. Retire them before ranking.
            _retire_partitions(db, tables)
        result = (
            {"refs": pinned}
            if op == "refs"
            else _apply(db, *snapshot, op, data, session)
        )
        checked = eligible()
        if checked == snapshot:
            if len(checked[1]) < len(pinned):
                _prune_tokens(db, *checked)
            return result
        snapshot = checked
    raise _Unavailable


def _retire_partitions(db, tables):
    from . import cog_token

    # The dedicated database holds exactly one authenticated binding.
    for table in (cog_token.TABLE_SEM, cog_token.TABLE_SEMMETA):
        if table in tables:
            db.execute(f"DELETE FROM {table}")


def _prune_tokens(db, scope, records):
    from . import cog_token

    tables = _manifest(db)[1]
    if cog_token.TABLE_DOC in tables:
        _retire_partitions(db, tables)
        _token(db, scope, "cleanup", dict(records=records, authoritative_full=True))


# Pre-existing MiniLM calibration, not fitted to the bounded evaluation.
_SEMANTIC_TAU = 0.6808
_OPTIONS = "query valid_at known_at semantic plan"
_FIELDS = {
    "bind": "ids",
    "refs": "",
    "forget": "",
    "timeline.put": "key ref valid_from valid_to expected_revision",
    "timeline.query": "valid_at known_at",
    "timeline.range": "valid_from valid_to known_from known_to",
    "timeline.retract": "key",
    "episodes.event_append": "events",
    "episodes.rebuild": "",
    "episodes.recall": "levels limit project_limit events_per_unit similarity_threshold",
    "episodes.separate": "similarity_threshold",
    "practice.put_procedure": "procedure_id version procedure",
    "practice.get_procedure": "procedure_id version",
    "practice.record_outcome": "procedure_id version observation",
    "practice.get_outcome": "procedure_id version attempt_id",
    "practice.assess": "procedure_id version context",
    "token.index": "semantic",
    "token.search": "query k min_score explain candidates semantic abstain",
    "retrieve": _OPTIONS + " max_routes max_candidates timeout_ms limit",
    "feedback": _OPTIONS + " channel event_id helpful ref",
    "undo": "event_id",
    "transition": "event_id source target",
    "prefetch": "source min_support limit",
}
_WRITES = {
    "bind",
    "forget",
    "timeline.put",
    "timeline.retract",
    "episodes.event_append",
    "episodes.rebuild",
    "practice.put_procedure",
    "practice.record_outcome",
    "token.index",
    "feedback",
    "undo",
    "transition",
}


def _token(db, scope, op, data):
    from . import cog_token

    result = cog_token.dispatch(
        db, scope, op, dict(data, encoder=cog_token.OnnxMiniLMEncoder.name)
    )
    if not result["ok"]:
        raise ValueError(result["error"])
    return result


def _route(db, scope, records, op, data):
    from . import cog_episodes, cog_router, cog_practice, cog_timeline
    from time import monotonic

    evidence = {}

    def lexical(query, quota):
        terms = set(re.findall(r"\w+", query.casefold()))
        scored = [
            (len(terms.intersection(re.findall(r"\w+", r["content"].casefold()))), r)
            for r in records
        ]
        return [
            _ref(r) for score, r in sorted(scored, key=lambda item: -item[0]) if score
        ]

    def episodes(query, quota):
        units = cog_episodes.dispatch(db, scope, "recall", {"records": records})[
            "units"
        ]
        terms = set(re.findall(r"\w+", query.casefold()))
        return [
            ref
            for unit in units
            if terms.intersection(re.findall(r"\w+", unit["summary"].casefold()))
            for ref in unit["citations"]
        ]

    def temporal(query, quota):
        point = {k: data[k] for k in ("valid_at", "known_at") if k in data}
        facts = cog_timeline.dispatch(db, scope, "query", point)["facts"]
        return [
            f["value"]
            for f in sorted(facts, key=lambda f: f["valid_from"], reverse=True)
        ]

    def practice(query, quota):
        plan = data["plan"]
        if not isinstance(plan, dict) or set(plan) != {
            "procedure_id",
            "version",
            "context",
        }:
            raise ValueError("expected a versioned plan with context")
        assessment = cog_practice.dispatch(
            db, scope, "assess", dict(plan, records=records)
        )
        if not assessment.get("preconditions_met"):
            return []
        proc = cog_practice.dispatch(
            db,
            scope,
            "get_procedure",
            dict(
                records=records,
                procedure_id=plan["procedure_id"],
                version=plan["version"],
            ),
        )["procedure"]
        return proc["refs"] + [
            r
            for b in assessment["branches"]
            for obs in b["observations"]
            for r in obs["refs"]
        ]

    def semantic(query, quota):
        hits = _token(
            db,
            scope,
            "search_bounded",
            dict(records=records, query=query, k=min(5, quota)),
        )
        # Gate each automatic contribution, not just the top hit. Direct
        # token.search remains an explicit ranking with optional min_score.
        return [hit["ref"] for hit in hits["results"] if hit["score"] > _SEMANTIC_TAU]

    def provider(name, fn):
        def fetch(owner, query, quota, deadline):
            refs = fn(query, quota)[:quota]
            if monotonic() >= deadline:
                raise TimeoutError
            evidence[name] = refs
            return refs

        return fetch

    channels = {"lexical": lexical, "episodes": episodes}
    if "valid_at" in data:
        channels["temporal"] = temporal
    if "plan" in data:
        channels["practice"] = practice
    if type(data.get("semantic", False)) is not bool:
        raise ValueError("semantic must be boolean")
    if data.get("semantic"):
        channels["semantic"] = semantic
    if op == "feedback":
        name = data["channel"]
        if name not in channels:
            raise ValueError("unavailable channel")
        channels = {name: channels[name]}
    providers = {name: provider(name, fn) for name, fn in channels.items()}
    result = cog_router.retrieve(db, scope, dict(data, records=records), providers)
    if op == "feedback":
        if data["ref"] not in result["refs"]:
            raise ValueError("no matching provider result")
        return cog_router.dispatch(
            db, scope, op, dict(data, records=records, confirmed=True)
        )
    result["evidence"] = {
        name: [r for r in refs if r in result["refs"]]
        for name, refs in evidence.items()
    }
    return result


def _apply(db, scope, records, op, data, session):
    from . import cog_episodes, cog_practice, cog_router, cog_timeline

    group, _, action = op.partition(".")
    if group == "timeline":
        if action == "put":
            data = dict(data)
            ref = data.pop("ref")
            if ref not in list(map(_ref, records)):
                raise ValueError("invalid reference")
            data["value"] = ref
        return cog_timeline.dispatch(db, scope, action, data)
    payload = dict(data, records=records)
    if group == "episodes":
        return cog_episodes.dispatch(db, scope, action, payload)
    if group == "practice":
        return cog_practice.dispatch(db, scope, action, payload)
    if group == "token":
        if action != "search":
            return _token(db, scope, action, payload)
        # Search never scans all vectors: either the bounded inverted-index
        # path, or an explicit caller list of at most 10 candidate refs.
        if "candidates" in payload:
            if "semantic" in payload or "abstain" in payload:
                raise ValueError("explicit candidates do not support semantic discovery or abstention")
            listed = payload["candidates"]
            if not isinstance(listed, list) or len(listed) > 10:
                raise ValueError("at most 10 candidates")
            return _token(db, scope, "search", payload)
        return _token(db, scope, "search_bounded", payload)
    if op in ("retrieve", "feedback"):
        result = _route(db, scope, records, op, data)
    else:
        result = cog_router.dispatch(
            db, scope, op, dict(payload, session=session, confirmed=op in _WRITES)
        )
    if "refs" in result:
        current = {r["id"]: r for r in records}
        result["items"] = [current[r["id"]] for r in result["refs"]]
    return result


def run(db, source, op, payload, *, confirm=False, session=None):
    """Execute one operation inside an explicit caller transaction; never commit it."""
    if not db.in_transaction:
        raise ValueError("begin a sidecar transaction first")
    if type(source) not in (Native, Authority):
        raise TypeError("trusted source adapter required")
    if (
        op not in _FIELDS
        or not isinstance(payload, dict)
        or payload.keys() - set(_FIELDS[op].split())
    ):
        raise ValueError("invalid operation or fields")
    if op in _WRITES and confirm is not True:
        raise PermissionError("explicit confirmation required")
    db.execute("SAVEPOINT cognition_call")
    try:
        return public_result(op, _dispatch(db, source, op, payload, session))
    except BaseException as exc:
        db.execute("ROLLBACK TO cognition_call")
        if isinstance(exc, _Invalidated):
            # Roll back the requested operation first, then retire invalid
            # cached representations within the caller's outer transaction.
            try:
                _prune_tokens(db, exc.scope, exc.records)
            except BaseException:
                db.execute("ROLLBACK TO cognition_call")
                raise
        if isinstance(exc, (_Unavailable, AuthenticationError, AuthorityClientError)):
            return {"status": "unavailable"}
        raise
    finally:
        db.execute("RELEASE cognition_call")


def main(argv=None):
    import argparse
    from contextlib import closing
    import sys

    parser = argparse.ArgumentParser(
        description="Opt-in private working set. Supply a JSON object on stdin and PALIMPSEST_COGNITION_TOKEN in the environment.",
        allow_abbrev=False,
    )
    parser.add_argument("operation", choices=sorted(_FIELDS))
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--native", metavar="DB")
    source.add_argument("--authority", metavar="LOOPBACK_MCP_URL")
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--sidecar", required=True, metavar="PRIVATE_DIR")
    parser.add_argument(
        "--session",
        help="Operator-assigned session identifier for transition and prefetch",
    )
    parser.add_argument(
        "--confirm", action="store_true", help="Approve this one sidecar mutation"
    )
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(1048577)
        if len(raw) > 1048576:
            raise ValueError("request too large")
        payload = json.loads(raw)
        token = os.environ["PALIMPSEST_COGNITION_TOKEN"]
        if args.native:
            store = Store(
                args.native,
                args.namespace,
                args.workspace,
                read_only=True,
                initialize=False,
            )
            adapter = Native(store, token)
        else:
            adapter = Authority(args.authority, args.namespace, args.workspace, token)
        with closing(sidecar(args.sidecar)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            result = run(
                db,
                adapter,
                args.operation,
                payload,
                confirm=args.confirm,
                session=args.session,
            )
            output = json.dumps(result, allow_nan=False)
    except Exception:
        # Authority failures, paths and rejected inputs may contain private data.
        print(
            "Cognition refused: check input, confirmation, credential, private directory and model configuration.",
            file=sys.stderr,
        )
        return 2
    print(output)
    return 1 if result.get("status") in ("unavailable", "error", "not_found") else 0


if __name__ == "__main__":
    raise SystemExit(main())
