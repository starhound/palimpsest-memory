"""Opt-in, scope-local procedural memory. No authority lookup or execution."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import groupby
from typing import Any

_Scope = tuple[str, str, str]
_Json = dict[str, Any]
_PRIMARY = "primary"
_PREVIEW_LIMIT = 64
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_SCHEMA_PROCEDURES = """
CREATE TABLE IF NOT EXISTS main.cog_practice_procedures (
    namespace TEXT NOT NULL, workspace TEXT NOT NULL, principal TEXT NOT NULL,
    procedure_id TEXT NOT NULL, version TEXT NOT NULL,
    body TEXT NOT NULL, bindings TEXT NOT NULL,
    PRIMARY KEY (namespace, workspace, principal, procedure_id, version)
) WITHOUT ROWID
"""
_SCHEMA_OUTCOMES = """
CREATE TABLE IF NOT EXISTS main.cog_practice_outcomes (
    namespace TEXT NOT NULL, workspace TEXT NOT NULL, principal TEXT NOT NULL,
    procedure_id TEXT NOT NULL, version TEXT NOT NULL, attempt_id TEXT NOT NULL,
    context TEXT NOT NULL, resolves TEXT,
    body TEXT NOT NULL, bindings TEXT NOT NULL,
    PRIMARY KEY (namespace, workspace, principal, procedure_id, version, attempt_id)
) WITHOUT ROWID
"""
_INDEX_CONTEXT = """
CREATE INDEX IF NOT EXISTS main.cog_practice_context
ON cog_practice_outcomes (namespace, workspace, principal, procedure_id, version,
    context, COALESCE(resolves, attempt_id), resolves IS NOT NULL, attempt_id)
"""


class _InputError(ValueError):
    pass


def _object(value: Any, required: set[str], optional: set[str] | None = None) -> _Json:
    if (not isinstance(value, dict) or not required <= value.keys()
            or value.keys() - required - (optional or set())):
        raise _InputError
    return value


def _text(value: Any, limit: int = 256) -> str:
    if (not isinstance(value, str) or not 0 < len(value) <= limit
            or not value.strip() or "\x00" in value or _SURROGATE.search(value)):
        raise _InputError
    return value


def _list(value: Any, limit: int, minimum: int = 0) -> list[Any]:
    if not isinstance(value, list) or not minimum <= len(value) <= limit:
        raise _InputError
    return value


def _facts(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > 32:
        raise _InputError
    return {_text(key): _text(fact) for key, fact in value.items()}


def _refs(value: Any) -> list[_Json]:
    refs = _list(value, 64, 1)
    seen = set()
    for ref in refs:
        _object(ref, {"id", "revision"})
        ident = _text(ref["id"])
        _text(ref["revision"])
        if ident in seen:
            raise _InputError
        seen.add(ident)
    return refs


def _steps(value: Any) -> None:
    seen = set()
    for step in _list(value, 32, 1):
        _object(step, {"id", "text"})
        ident = _text(step["id"])
        _text(step["text"], 2048)
        if ident in seen:
            raise _InputError
        seen.add(ident)


def _procedure(value: Any) -> _Json:
    proc = _object(value, {"refs", "preconditions", "steps", "alternatives"})
    _refs(proc["refs"])
    _facts(proc["preconditions"])
    _steps(proc["steps"])
    seen = {_PRIMARY}
    for branch in _list(proc["alternatives"], 8):
        _object(branch, {"id", "steps"}, {"on_primary_failure"})
        ident = _text(branch["id"])
        if ident in seen:
            raise _InputError
        seen.add(ident)
        _steps(branch["steps"])
        if "on_primary_failure" in branch:
            codes = [_text(code) for code in _list(branch["on_primary_failure"], 32, 1)]
            if len(codes) != len(set(codes)):
                raise _InputError
    return proc


def _observation(value: Any) -> _Json:
    obs = _object(value, {"attempt_id", "context", "branch_id", "outcome", "trace", "refs"},
                  {"failure_code", "resolves"})
    ident = _text(obs["attempt_id"])
    _text(obs["branch_id"])
    _facts(obs["context"])
    _refs(obs["refs"])
    for step_id in _list(obs["trace"], 32):
        _text(step_id)
    if obs["outcome"] == "failure" and "failure_code" in obs and "resolves" not in obs:
        _text(obs["failure_code"])
    elif obs["outcome"] == "success" and "failure_code" not in obs:
        if "resolves" in obs and _text(obs["resolves"]) == ident:
            raise _InputError
    else:
        raise _InputError
    return obs


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


class _Evidence:
    """An integration-supplied authorization snapshot; no scope is inferred from it."""

    def __init__(self, records: Any):
        self._records: dict[str, tuple[str, str]] = {}
        self._hashes: dict[str, str] = {}
        for record in _list(records, 4096):
            _object(record, {"id", "revision", "content"}, {"metadata"})
            ident = _text(record["id"])
            revision = _text(record["revision"])
            content = record["content"]
            if (ident in self._records or not isinstance(content, str)
                    or _SURROGATE.search(content)
                    or ("metadata" in record and not isinstance(record["metadata"], dict))):
                raise _InputError
            self._records[ident] = (revision, content)

    def bind(self, refs: list[_Json]) -> dict[str, str] | None:
        hashes = {}
        for ref in refs:
            ident = ref["id"]
            record = self._records.get(ident)
            if record is None or record[0] != ref["revision"]:
                return None
            if ident not in self._hashes:
                self._hashes[ident] = hashlib.sha256(record[1].encode("utf-8")).hexdigest()
            hashes[ident] = self._hashes[ident]
        return hashes

    def visible(self, row: tuple[str, str] | None) -> _Json | None:
        if row is None:
            return None
        body = json.loads(row[0])
        hashes = self.bind(_refs(body["refs"]))
        return body if hashes is not None and hashes == json.loads(row[1]) else None


def _has_schema(db: sqlite3.Connection) -> bool:
    return db.execute("""
        SELECT 1 FROM main.sqlite_schema
        WHERE type = 'table' AND name = 'cog_practice_procedures'
    """).fetchone() is not None


def _find_procedure(db: sqlite3.Connection, key: tuple[str, ...]) -> tuple[str, str] | None:
    if not _has_schema(db):
        return None
    return db.execute("""
        SELECT body, bindings FROM main.cog_practice_procedures
        WHERE (namespace, workspace, principal, procedure_id, version) = (?, ?, ?, ?, ?)
    """, key).fetchone()


@contextmanager
def _write(db: sqlite3.Connection) -> Iterator[None]:
    # An outer transaction is mandatory; releasing an outermost savepoint commits.
    db.execute("SAVEPOINT cog_practice_dispatch")
    try:
        yield
        db.execute("RELEASE cog_practice_dispatch")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK TO cog_practice_dispatch")
            db.execute("RELEASE cog_practice_dispatch")
        raise


def _error(code: str) -> _Json:
    return {"status": "error", "code": code}


def _not_found() -> _Json:
    return {"status": "not_found"}


def _put(db: sqlite3.Connection, key: tuple[str, ...], evidence: _Evidence, proc: _Json) -> _Json:
    hashes = evidence.bind(proc["refs"])
    if hashes is None:
        return _not_found()
    with _write(db):
        db.execute(_SCHEMA_PROCEDURES)
        db.execute(_SCHEMA_OUTCOMES)
        db.execute(_INDEX_CONTEXT)
        row = _find_procedure(db, key)
        if row is not None:
            if evidence.visible(row) is None:
                return _not_found()
            return {"status": "unchanged"} if row[0] == _dump(proc) else _error("conflict")
        db.execute("""
            INSERT INTO main.cog_practice_procedures
                (namespace, workspace, principal, procedure_id, version, body, bindings)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (*key, _dump(proc), _dump(hashes)))
    return {"status": "created"}


def _branches(proc: _Json) -> Iterator[tuple[str, str, list[str]]]:
    yield _PRIMARY, "primary", [step["id"] for step in proc["steps"]]
    for alt in proc["alternatives"]:
        yield alt["id"], "hypothetical", [step["id"] for step in alt["steps"]]


def _preconditions_met(proc: _Json, context: dict[str, str]) -> bool:
    return all(context.get(key) == val for key, val in proc["preconditions"].items())


def _find_outcome(db: sqlite3.Connection, key: tuple[str, ...], attempt: str) -> tuple[str, str] | None:
    return db.execute("""
        SELECT body, bindings FROM main.cog_practice_outcomes
        WHERE (namespace, workspace, principal, procedure_id, version, attempt_id)
            = (?, ?, ?, ?, ?, ?)
    """, (*key, attempt)).fetchone()


def _resolution_matches(obs: _Json, target: _Json | None) -> bool:
    return (target is not None and target["outcome"] == "failure"
            and obs["resolves"] == target["attempt_id"]
            and target["branch_id"] == obs["branch_id"] and target["context"] == obs["context"])


def _has_live_resolution_target(db: sqlite3.Connection, key: tuple[str, ...],
                                evidence: _Evidence, obs: _Json) -> bool:
    if "resolves" not in obs:
        return True
    return _resolution_matches(obs, evidence.visible(_find_outcome(db, key, obs["resolves"])))


def _record(db: sqlite3.Connection, key: tuple[str, ...], evidence: _Evidence, obs: _Json) -> _Json:
    hashes = evidence.bind(obs["refs"])
    if hashes is None:
        return _not_found()
    with _write(db):
        proc = evidence.visible(_find_procedure(db, key))
        if proc is None:
            return _not_found()
        row = _find_outcome(db, key, obs["attempt_id"])
        if row is not None:
            previously = evidence.visible(row)
            if previously is None or not _has_live_resolution_target(db, key, evidence, previously):
                return _not_found()
        if not _preconditions_met(proc, obs["context"]):
            return _error("preconditions_not_met")
        steps = next((steps for branch, _, steps in _branches(proc) if branch == obs["branch_id"]), None)
        trace = obs["trace"]
        if (steps is None or not trace or trace != steps[:len(trace)]
                or (obs["outcome"] == "success" and trace != steps)):
            return _error("invalid_trace")
        if not _has_live_resolution_target(db, key, evidence, obs):
            return _not_found()
        if row is not None:
            return {"status": "unchanged"} if row[0] == _dump(obs) else _error("conflict")
        db.execute("""
            INSERT INTO main.cog_practice_outcomes (namespace, workspace, principal,
                procedure_id, version, attempt_id, context, resolves, body, bindings)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (*key, obs["attempt_id"], _dump(obs["context"]), obs.get("resolves"),
              _dump(obs), _dump(hashes)))
    return {"status": "recorded"}


def _observed(obs: _Json) -> _Json:
    return {**obs, "kind": "observed"}


def _get_outcome(db: sqlite3.Connection, key: tuple[str, ...], evidence: _Evidence,
                 attempt: str) -> _Json:
    if not _has_schema(db):
        return _not_found()
    row = db.execute("""
        SELECT p.body, p.bindings, o.body, o.bindings, t.body, t.bindings
        FROM main.cog_practice_procedures AS p
        JOIN main.cog_practice_outcomes AS o USING (namespace, workspace, principal, procedure_id, version)
        LEFT JOIN main.cog_practice_outcomes AS t
          ON (t.namespace, t.workspace, t.principal, t.procedure_id, t.version, t.attempt_id)
           = (o.namespace, o.workspace, o.principal, o.procedure_id, o.version, o.resolves)
        WHERE (p.namespace, p.workspace, p.principal, p.procedure_id, p.version, o.attempt_id)
            = (?, ?, ?, ?, ?, ?)
    """, (*key, attempt)).fetchone()
    if row is None or evidence.visible(row[:2]) is None:
        return _not_found()
    obs = evidence.visible(row[2:4])
    if obs is None:
        return _not_found()
    if "resolves" in obs and not _resolution_matches(obs, evidence.visible(row[4:] if row[4] else None)):
        return _not_found()
    return {"status": "ok", "observation": _observed(obs)}


def _accumulate(branches: dict[str, _Json], triggers: dict[str, list[_Json]],
                evidence: _Evidence, rows: Iterator[tuple]) -> None:
    # A failed attempt and successes explicitly resolving it are adjacent. The
    # failed attempt sorts first, so we never need to retain an unbounded ID set.
    for _, group in groupby(rows, key=lambda row: row[1]):
        failure = None
        resolved = False
        for _, _, _, _, body, bindings in group:
            obs = evidence.visible((body, bindings))
            if obs is None:
                continue
            if obs.get("resolves") is not None:
                if not _resolution_matches(obs, failure):
                    continue
                resolved = True
            elif obs["outcome"] == "failure":
                failure = obs
            branch = branches[obs["branch_id"]]
            count = "successes" if obs["outcome"] == "success" else "failures"
            branch["score"][count] += 1
            if len(branch["observations"]) < _PREVIEW_LIMIT:
                branch["observations"].append(_observed(obs))
        if failure is not None and not resolved:
            branch = branches[failure["branch_id"]]
            attempt, code = failure["attempt_id"], failure["failure_code"]
            warnings = branch["retry_warnings"]
            branch["retry_warning_count"] += 1
            if len(warnings) < _PREVIEW_LIMIT:
                warnings.append({"attempt_id": attempt, "failure_code": code})
            if failure["branch_id"] == _PRIMARY:
                for alternative in triggers.get(code, ()):
                    alternative["triggered_by_count"] += 1
                    if len(alternative["triggered_by"]) < _PREVIEW_LIMIT:
                        alternative["triggered_by"].append(attempt)


def _assess(db: sqlite3.Connection, key: tuple[str, ...], evidence: _Evidence,
            context: dict[str, str]) -> _Json:
    if not _has_schema(db):
        return _not_found()
    # Select the procedure and its observations in one SQLite snapshot.
    with _assessment_cursor(db, key, context) as rows:
        first = rows.fetchone()
        if first is None or first[0] != 0:
            return _not_found()
        proc = evidence.visible(first[4:])
        if proc is None:
            return _not_found()
        branches: dict[str, _Json] = {
            branch: {"branch_id": branch, "kind": kind, "observations": [],
                     "retry_warnings": [], "retry_warning_count": 0,
                     "score": {"successes": 0, "failures": 0}}
            for branch, kind, _ in _branches(proc)
        }
        triggers: dict[str, list[_Json]] = defaultdict(list)
        for alternative in proc["alternatives"]:
            summary = branches[alternative["id"]]
            summary.update(triggered_by=[], triggered_by_count=0)
            for code in alternative.get("on_primary_failure", ()):
                triggers[code].append(summary)
        met = _preconditions_met(proc, context)
        if met:
            _accumulate(branches, triggers, evidence, iter(rows))
    for branch in branches.values():
        score = branch["score"]
        support = score["successes"] + score["failures"]
        score.update(support=support, success_rate=score["successes"] / support if support else None,
                     failure_rate=score["failures"] / support if support else None)
    return {"status": "ok", "preconditions_met": met, "assessment_basis": "authorized_observations",
            "branches": list(branches.values())}


@contextmanager
def _assessment_cursor(db: sqlite3.Connection, key: tuple[str, ...],
                       context: dict[str, str]) -> Iterator[sqlite3.Cursor]:
    rows = db.execute("""
        SELECT 0 AS section, '' AS attempt_group, 0 AS linked, '' AS attempt, body, bindings
        FROM main.cog_practice_procedures
        WHERE (namespace, workspace, principal, procedure_id, version) = (?, ?, ?, ?, ?)
        UNION ALL
        SELECT 1, COALESCE(resolves, attempt_id), resolves IS NOT NULL, attempt_id, body, bindings
        FROM main.cog_practice_outcomes
        WHERE (namespace, workspace, principal, procedure_id, version, context) = (?, ?, ?, ?, ?, ?)
        ORDER BY section, attempt_group, linked, attempt
    """, (*key, *key, _dump(context)))
    try:
        yield rows
    finally:
        rows.close()


def _forget_source(db: sqlite3.Connection, scope: _Scope, ident: str, revision: str | None) -> None:
    params = (*scope, ident, revision)
    # Freeze the sets before deleting rows that can serve as resolution targets.
    db.execute("""
        WITH wanted(namespace, workspace, principal, id, revision) AS (VALUES (?, ?, ?, ?, ?)),
        doomed_versions AS MATERIALIZED (
            SELECT p.procedure_id, p.version FROM main.cog_practice_procedures AS p
            JOIN wanted USING (namespace, workspace, principal), json_each(p.body, '$.refs') AS r
            WHERE json_extract(r.value, '$.id') = wanted.id AND
                (wanted.revision IS NULL OR json_extract(r.value, '$.revision') = wanted.revision)
        ), doomed_attempts AS MATERIALIZED (
            SELECT o.procedure_id, o.version, o.attempt_id FROM main.cog_practice_outcomes AS o
            JOIN wanted USING (namespace, workspace, principal), json_each(o.body, '$.refs') AS r
            WHERE json_extract(r.value, '$.id') = wanted.id AND
                (wanted.revision IS NULL OR json_extract(r.value, '$.revision') = wanted.revision)
        )
        DELETE FROM main.cog_practice_outcomes
        WHERE (namespace, workspace, principal) = (SELECT namespace, workspace, principal FROM wanted)
          AND ((procedure_id, version) IN doomed_versions
            OR (procedure_id, version, attempt_id) IN doomed_attempts
            OR (procedure_id, version, resolves) IN doomed_attempts)
    """, params)
    db.execute("""
        WITH wanted(namespace, workspace, principal, id, revision) AS (VALUES (?, ?, ?, ?, ?))
        DELETE FROM main.cog_practice_procedures
        WHERE (namespace, workspace, principal) = (SELECT namespace, workspace, principal FROM wanted)
          AND EXISTS (
            SELECT 1 FROM wanted, json_each(cog_practice_procedures.body, '$.refs') AS r
            WHERE json_extract(r.value, '$.id') = wanted.id AND
                (wanted.revision IS NULL OR json_extract(r.value, '$.revision') = wanted.revision)
          )
    """, params)


def _forget(db: sqlite3.Connection, scope: _Scope, payload: _Json) -> _Json:
    selector = _object(payload, set(), {"procedure_id", "version", "source_id", "source_revision"})
    by_source = "source_id" in selector
    if by_source:
        _object(selector, {"source_id"}, {"source_revision"})
        ident = _text(selector["source_id"])
        revision = _text(selector["source_revision"]) if "source_revision" in selector else None
    else:
        _object(selector, {"procedure_id", "version"})
        key = (*scope, _text(selector["procedure_id"]), _text(selector["version"]))
    if not db.in_transaction:
        return _error("transaction_required")
    with _write(db):
        if _has_schema(db):
            if by_source:
                _forget_source(db, scope, ident, revision)
            else:
                db.execute("""
                    DELETE FROM main.cog_practice_outcomes
                    WHERE (namespace, workspace, principal, procedure_id, version) = (?, ?, ?, ?, ?)
                """, key)
                db.execute("""
                    DELETE FROM main.cog_practice_procedures
                    WHERE (namespace, workspace, principal, procedure_id, version) = (?, ?, ?, ?, ?)
                """, key)
    return {"status": "forgotten"}


def dispatch(db: sqlite3.Connection, scope: _Scope, op: str, payload: _Json) -> _Json:
    """Dispatch against a trusted scope and current authorized records. See docs/cog_practice.md."""
    try:
        if not isinstance(scope, tuple) or len(scope) != 3:
            raise _InputError
        for part in scope:
            _text(part)
        if op == "forget":
            return _forget(db, scope, payload)
        extra = {"get_procedure": set(), "put_procedure": {"procedure"},
                 "assess": {"context"}, "record_outcome": {"observation"},
                 "get_outcome": {"attempt_id"}}
        if not isinstance(op, str) or op not in extra:
            return _error("unknown_operation")
        required = {"procedure_id", "version", "records"}
        _object(payload, required | extra[op])
        key = (*scope, _text(payload["procedure_id"]), _text(payload["version"]))
        evidence = _Evidence(payload["records"])
        if op == "put_procedure":
            proc = _procedure(payload["procedure"])
            if not db.in_transaction:
                return _error("transaction_required")
            return _put(db, key, evidence, proc)
        if op == "record_outcome":
            obs = _observation(payload["observation"])
            if not db.in_transaction:
                return _error("transaction_required")
            return _record(db, key, evidence, obs)
        if op == "assess":
            return _assess(db, key, evidence, _facts(payload["context"]))
        if op == "get_outcome":
            return _get_outcome(db, key, evidence, _text(payload["attempt_id"]))
        proc = evidence.visible(_find_procedure(db, key))
        if proc is None:
            return _not_found()
        proc["alternatives"] = [{**alt, "kind": "hypothetical"} for alt in proc["alternatives"]]
        return {"status": "ok", "procedure": proc}
    except _InputError:
        return _error("invalid_input")
